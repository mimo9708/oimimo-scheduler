"""排单工具 — 数据库层 (sqlite3)

连接管理、建表、CRUD 查询函数。
"""

import sqlite3
import os
import re
import sys
import time
import json
import shutil
import logging
import tempfile
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta

# Spec 45（A03-1，D26）：金额计算服务（services 不 import db，无循环导入；
# 依赖由其 init() 在下方注册——见 _calc_financials 转发壳处）
from services import (finance as _finance, payment as _payment, archive as _archive,
                      stats as _stats, query as _query, stage_flow as _stage_flow)

logger = logging.getLogger(__name__)


def data_dir() -> str:
    """数据目录：orders.db / exports/ 等可写文件所在处。
    PyInstaller 冻结时为 exe 所在目录（持久化）；开发时为 db.py 所在目录。"""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


DB_PATH = os.path.join(data_dir(), 'orders.db')

# P22a 数据备份：默认与 orders.db 同目录下的 backups/ 子目录（可通过设置自定义）
DEFAULT_BACKUP_DIR = os.path.join(data_dir(), 'backups')
MAX_BACKUPS = 10


def get_backup_dir() -> str:
    """获取备份目录：用户自定义 > 默认值（exe 同级 backups/）。
    每次调用实时查 settings 表，确保用户切换路径后立即生效。
    """
    try:
        conn = get_db()
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'backup_dir'"
        ).fetchone()
        conn.close()
        if row and row['value'] and os.path.isdir(row['value']):
            return row['value']
    except Exception as e:
        logger.error('读取备份目录设置失败: %s', e)
    return DEFAULT_BACKUP_DIR


def set_backup_dir(path: str) -> tuple:
    """设置备份目录：校验路径存在且可写。
    返回 (True, 消息) 或 (False, 错误信息)。
    """
    path = path.strip()
    if not path:
        update_settings({'backup_dir': ''})
        return (True, f'已恢复默认备份目录：{DEFAULT_BACKUP_DIR}')
    if not os.path.isdir(path):
        return (False, '目录不存在')
    if not os.access(path, os.W_OK):
        return (False, '目录无写入权限')
    update_settings({'backup_dir': path})
    return (True, f'备份目录已设置为：{path}')


def get_db() -> sqlite3.Connection:
    """获取数据库连接（row_factory + 外键约束）

    P19-F10：journal_mode=WAL 为库级持久设置（写入 DB header），进程启动 init_db
    一次性设置即可，不再每连接重复执行；foreign_keys 是连接级非持久 pragma，
    必须每连接设置，否则外键约束（SET NULL/CASCADE）静默失效，故保留。
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def transaction():
    """写入事务（P19-F5）：单连接，正常退出 commit、异常 rollback、始终 close。

    多步写入（插入+重算、重命名+设置更新、批量操作）必须包在同一事务里，
    中途失败整体回滚，不留半成品。业务函数通过 `conn=None` 参数复用事务连接。
    """
    conn = get_db()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════════
# Spec 33 卡 165：幂等自动迁移引擎（M0-M19）
# 唯一不可逆数据动作——四重兜底：M0 预审计 + 原文件 rename 保留 +
# 失败降级兼容模式 + user_version 自愈
# ═══════════════════════════════════════════════════════════

ENUM_CODE_MIGRATION_VERSION = 33


def _enum_codes_migrated(conn) -> bool:
    """PRAGMA user_version >= 33 即已迁移（D11：不用 settings 标记键）。"""
    return conn.execute('PRAGMA user_version').fetchone()[0] >= ENUM_CODE_MIGRATION_VERSION


def _map_stage_flow_text(raw):
    """M6/M7/M15 共用纯函数：JSON 数组里每个 stage 的 name 换 code。
    返回 (新文本, 变更次数)。非 JSON / 非 list 原样返回。"""
    if not raw:
        return raw, 0
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return raw, 0
    if not isinstance(data, list):
        return raw, 0
    changed = 0
    stage_map = LEGACY_LABEL_TO_CODE.get('stage', {})
    for entry in data:
        stages = entry.get('stages') if isinstance(entry, dict) else None
        targets = stages if isinstance(stages, list) else ([entry] if isinstance(entry, dict) else [])
        for st in targets:
            if not isinstance(st, dict) or 'name' not in st:
                continue
            new = stage_map.get(st['name'], st['name'])
            if new != st['name']:
                st['name'] = new
                changed += 1
    return json.dumps(data, ensure_ascii=False), changed


def _rename_settings_key(conn, prefix: str, mapping: dict) -> int:
    """M8/M9/M10/M17 共用纯函数：把 cal_<kind>_<中文后缀> 换键为 cal_<kind>_<code>。
    只处理命中映射的键；自定义值键不动。返回换键数。"""
    rows = conn.execute(
        'SELECT key, value FROM settings WHERE key LIKE ?', (prefix + '%',)
    ).fetchall()
    n = 0
    for key, value in rows:
        label = key[len(prefix):]
        code = mapping.get(label)
        if not code or code == label:
            continue
        new_key = prefix + code
        conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)',
                     (new_key, value))
        conn.execute('DELETE FROM settings WHERE key = ?', (key,))
        n += 1
    return n


def _m0_pre_audit(conn) -> list:
    """M0 保留字碰撞预审计（D17 第 3 层）。返回冲突列表；非空即中止迁移。"""
    conflicts = []
    for kind, column in ENUM_FIELD.items():
        legal_codes = set(CODE_TO_LABEL.get(kind, {}))
        legacy_labels = set(LEGACY_LABEL_TO_CODE.get(kind, {}))
        rows = conn.execute(
            f'SELECT {column} AS v, COUNT(*) AS n FROM orders '
            f'WHERE {column} IS NOT NULL GROUP BY {column}'
        ).fetchall()
        for r in rows:
            v = r[0] if isinstance(r, tuple) else r['v']
            if not isinstance(v, str):
                continue
            if is_ambiguous_in_column(kind, v):
                conflicts.append(
                    f'{column}(kind={kind}) 存自定义值 {ascii(v)}，与本列系统 code 同名，'
                    f'转码后无法区分，影响 {r[1] if isinstance(r, tuple) else r["n"]} 行')
    return conflicts


def _migrate_enum_codes(conn) -> None:
    """M0-M18 全项迁移（单事务内调用，不含 M19——M19 是常态守卫独立运行）。
    异常由调用方捕获并走 D12 降级。"""
    # M0
    conflicts = _m0_pre_audit(conn)
    if conflicts:
        raise EnumCollisionError('M0 保留字碰撞预审计未通过：\n' + '\n'.join(conflicts))

    # 确保 choice_items 表存在
    ensure_choice_items_table(conn)

    # M4/M5 前置：seed 得到 source/commission_type 的完整 label→code 表
    _all_maps = seed_choice_items(conn)
    src_map = _all_maps.get('source', {})
    cmt_map = _all_maps.get('commission_type', {})

    col_maps = {
        'current_stage': LEGACY_LABEL_TO_CODE.get('stage', {}),
        'ddl_status': LEGACY_LABEL_TO_CODE.get('ddl', {}),
        'payment_status': LEGACY_LABEL_TO_CODE.get('payment', {}),
        'source': src_map,
        'commission_type': cmt_map,
    }

    # M1-M5：CASE 批量转码（不带 updated_at，D16）
    for kind, column in ENUM_FIELD.items():
        mapping = {k: v for k, v in col_maps[column].items() if k != v}
        if not mapping:
            continue
        cases = ' '.join(f"WHEN ? THEN ?" for _ in mapping)
        params = []
        for old, code in mapping.items():
            params.extend([old, code])
        olds = list(mapping.keys())
        ph = ','.join('?' * len(olds))
        cur = conn.execute(
            f'UPDATE orders SET {column} = CASE {column} {cases} ELSE {column} END '
            f'WHERE {column} IN ({ph})', params + olds)
        if cur.rowcount:
            logger.info('enum-mig M1-5/%s: %d 行', column, cur.rowcount)

    # M6 orders.stage_flow
    m6 = 0
    for row in conn.execute(
            "SELECT id, stage_flow FROM orders WHERE stage_flow IS NOT NULL AND stage_flow!=''").fetchall():
        oid = row[0] if isinstance(row, tuple) else row['id']
        raw = row[1] if isinstance(row, tuple) else row['stage_flow']
        new, n = _map_stage_flow_text(raw)
        if n:
            conn.execute('UPDATE orders SET stage_flow=? WHERE id=?', (new, oid))
            m6 += n
    if m6:
        logger.info('enum-mig M6/stage_flow: %d 处阶段名', m6)

    # M7 order_templates.data_json（含内层二次字符串化）
    m7 = 0
    try:
        for row in conn.execute(
                'SELECT id, data_json FROM order_templates WHERE data_json IS NOT NULL').fetchall():
            tid = row[0] if isinstance(row, tuple) else row['id']
            dj = row[1] if isinstance(row, tuple) else row['data_json']
            try:
                obj = json.loads(dj)
            except (ValueError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            touched = 0
            for field in ('source', 'current_stage', 'payment_status', 'ddl_status', 'commission_type'):
                if field in obj and isinstance(obj[field], str):
                    m = col_maps.get(field, {})
                    nv = m.get(obj[field], obj[field])
                    if nv != obj[field]:
                        obj[field] = nv
                        touched += 1
            inner = obj.get('stage_flow')
            if isinstance(inner, str):
                new_inner, n = _map_stage_flow_text(inner)
                if n:
                    obj['stage_flow'] = new_inner
                    touched += n
            if touched:
                conn.execute('UPDATE order_templates SET data_json=? WHERE id=?',
                             (json.dumps(obj, ensure_ascii=False), tid))
                m7 += touched
    except Exception:
        pass  # order_templates 表可能不存在
    if m7:
        logger.info('enum-mig M7/order_templates: %d 处', m7)

    # M8-M10 settings cal_* 换键
    _CAL_PREFIX = {'cal_stage_': 'current_stage', 'cal_ddl_': 'ddl_status',
                   'cal_payment_': 'payment_status', 'cal_source_': 'source',
                   'cal_commission_': 'commission_type'}
    m8_total = 0
    for prefix, column in _CAL_PREFIX.items():
        m8_total += _rename_settings_key(conn, prefix, col_maps[column])
    if m8_total:
        logger.info('enum-mig M8-10/cal_*: %d 键', m8_total)

    # M11 default_fee_* → choice_items.default_fee_pct 列
    m11 = 0
    for row in conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE 'default_fee_%'").fetchall():
        key = row[0] if isinstance(row, tuple) else row['key']
        value = row[1] if isinstance(row, tuple) else row['value']
        label = key[len('default_fee_'):]
        code = src_map.get(label)
        if not code:
            continue
        try:
            conn.execute('UPDATE choice_items SET default_fee_pct=? WHERE kind=? AND code=?',
                         (float(value or 0), 'source', code))
            conn.execute('DELETE FROM settings WHERE key=?', (key,))
            m11 += 1
        except (TypeError, ValueError):
            logger.warning('enum-mig M11 跳过非数值费率 %s', ascii(key))
    if m11:
        logger.info('enum-mig M11/default_fee: %d 键搬入列', m11)

    # M12 platform_sources → choice_items.is_platform 列
    plat_row = conn.execute("SELECT value FROM settings WHERE key='platform_sources'").fetchone()
    if plat_row:
        plats = [x.strip() for x in (plat_row[0] or '').split(',') if x.strip()]
        for label in plats:
            code = src_map.get(label)
            if code:
                conn.execute('UPDATE choice_items SET is_platform=1 WHERE kind=? AND code=?',
                             ('source', code))
        conn.execute("DELETE FROM settings WHERE key='platform_sources'")
        logger.info('enum-mig M12/platform_sources: %d 个搬入列', len(plats))

    # M13 source_list / commission_type_list 删键（顺序已进 sort_order）
    for key in ('source_list', 'commission_type_list'):
        conn.execute('DELETE FROM settings WHERE key=?', (key,))

    # M14 payment_status_list 直删
    conn.execute("DELETE FROM settings WHERE key='payment_status_list'")

    # M15 settings.stage_flows JSON
    sf = conn.execute("SELECT value FROM settings WHERE key='stage_flows'").fetchone()
    if sf:
        new, n = _map_stage_flow_text(sf[0])
        if n:
            conn.execute("UPDATE settings SET value=? WHERE key='stage_flows'", (new,))
            logger.info('enum-mig M15/stage_flows: %d 处', n)

    # M16 stats_lab_presets JSON
    sp = conn.execute("SELECT value FROM settings WHERE key='stats_lab_presets'").fetchone()
    if sp:
        m16 = 0
        try:
            presets = json.loads(sp[0])
        except (ValueError, TypeError):
            presets = []
        for p in presets if isinstance(presets, list) else []:
            filters = (p.get('config') or {}).get('filters') or {}
            for field in ENUM_FIELD:
                if field in filters:
                    m = col_maps.get(field, {})
                    nv = m.get(filters[field], filters[field])
                    if nv != filters[field]:
                        filters[field] = nv
                        m16 += 1
        if m16:
            conn.execute("UPDATE settings SET value=? WHERE key='stats_lab_presets'",
                         (json.dumps(presets, ensure_ascii=False),))
            logger.info('enum-mig M16/stats_lab_presets: %d 处', m16)

    # M17 palette_presets colors 字典换键
    pp = conn.execute("SELECT value FROM settings WHERE key='palette_presets'").fetchone()
    if pp:
        m17 = 0
        try:
            presets = json.loads(pp[0])
        except (ValueError, TypeError):
            presets = []
        for preset in presets if isinstance(presets, list) else []:
            colors = preset.get('colors')
            if not isinstance(colors, dict):
                continue
            newcolors = {}
            for k, v in colors.items():
                nk = k
                for prefix, column in _CAL_PREFIX.items():
                    if k.startswith(prefix):
                        label = k[len(prefix):]
                        code = col_maps[column].get(label)
                        if code and code != label:
                            nk = prefix + code
                            m17 += 1
                        break
                newcolors[nk] = v
            if m17:
                preset['colors'] = newcolors
        if m17:
            conn.execute("UPDATE settings SET value=? WHERE key='palette_presets'",
                         (json.dumps(presets, ensure_ascii=False),))
            logger.info('enum-mig M17/palette_presets: %d 键', m17)

    # M18 platform_fee_* 死配置直删
    pf = conn.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'platform_fee_%'").fetchone()[0]
    if pf:
        conn.execute("DELETE FROM settings WHERE key LIKE 'platform_fee_%'")
        logger.info('enum-mig M18/platform_fee_*: %d 键删除', pf)

    # 版本闸
    conn.execute(f'PRAGMA user_version = {ENUM_CODE_MIGRATION_VERSION}')
    logger.info('enum-mig 完成，user_version = %d', ENUM_CODE_MIGRATION_VERSION)


def _m19_normalize_enum_columns(conn) -> None:
    """Spec33 M19 常态守卫：把 orders 表 3 列中命中冻结表已知旧值的行归一到 code。

    只认 LEGACY_LABEL_TO_CODE 已知旧值，绝不猜测（自定义阶段名/脏值原样保留）。
    天然幂等：已是 code 的值不命中 WHERE IN 子句。
    不带 updated_at（D16：避免 ETag 漂移惊动已订阅日历客户端）。
    """
    for kind, column in (('stage', 'current_stage'), ('ddl', 'ddl_status'), ('payment', 'payment_status')):
        mapping = LEGACY_LABEL_TO_CODE.get(kind, {})
        if not mapping:
            continue
        old_vals = list(mapping.keys())
        placeholders = ','.join('?' * len(old_vals))
        # 构建 CASE 表达式：旧值 → code
        case_parts = []
        params = []
        for old, code in mapping.items():
            case_parts.append(f"WHEN ? THEN ?")
            params.extend([old, code])
        case_sql = f"CASE {column} {' '.join(case_parts)} ELSE {column} END"
        cur = conn.execute(
            f"UPDATE orders SET {column} = {case_sql} WHERE {column} IN ({placeholders})",
            params + old_vals
        )
        if cur.rowcount:
            logger.info('enum-mig M19/%s: %d 行归一', column, cur.rowcount)


def _m20_retire_debt_status(conn) -> int:
    """Spec 90：收款状态「欠款」（debt）已从枚举删除 → 存量 debt 行归到 unpaid。

    幂等：只命中 payment_status IN ('debt','欠款') 的行（正常库 0 行 → 零写入）。
    同时清理 settings 里自带的死配色键 cal_payment_debt（每库默认都有）。
    返回被改写的订单行数。
    """
    cur = conn.execute(
        "UPDATE orders SET payment_status='unpaid', "
        "updated_at=datetime('now','localtime') "
        "WHERE payment_status IN ('debt','欠款')")
    if cur.rowcount:
        logger.info('Spec90 M20：%d 单 payment_status=debt → unpaid', cur.rowcount)
    try:
        conn.execute("DELETE FROM settings WHERE key='cal_payment_debt'")
    except Exception:
        pass
    return cur.rowcount


# ═══════════════════════════════════════════════════════════
# Spec 43 · 发布安全防线（F1 / F2 / F4 / F6）
#   D8  副本迁移 + 校验通过后原子换入：原库在校验通过前零写入
#   D9  准入校验：结构 + INV-1~8 + 计数守恒 + integrity_check
#   D10 失败现场包：升级前备份 / 未改动的原库 / 失败副本 / 日志 / 还原指引
# ═══════════════════════════════════════════════════════════

class MigrationError(Exception):
    """升级/迁移失败。调用方**必须拒绝启动**（F4 / D1），禁止静默降级。"""


class EnumCollisionError(MigrationError):
    """M0 保留字碰撞预审计未通过（用户自定义值与系统 code 同名）。

    与普通 MigrationError 区别：这是**可预期的用户数据形态问题**（非程序故障），
    不阻断启动——降级为「仅提示 + 恢复指引」，用户处理碰撞后再升级。
    """


class UpgradeValidationError(MigrationError):
    """升级准入校验未通过（INV 违例 / 结构 / integrity / 计数不守恒）。

    与普通 MigrationError 区别：**可预期的历史数据形态问题**（如老库有归档未收款的
    退单 → INV-6 违例），不阻断启动——降级为「仅提示 + 恢复指引」。
    原库未被改动、升级未换入；用户按指引处理后重启会自动重试升级。
    """


class ReadOnlyError(Exception):
    """结构体检未通过 → 只读模式，写操作被拒（F2 / D5）。"""


# 启动体检的期望结构（表 → 必需列集合；来源 = 本文件建表语句）
EXPECTED_SCHEMA = {
    'orders': ['id', 'project_name', 'current_stage', 'payment_status', 'payment_mode',
               'actual_received', 'is_archived', 'completed_at', 'scheduled_start',
               'scheduled_end', 'commission_type', 'source', 'income', 'deposit',
               'balance', 'discounted_income', 'platform_fee', 'ddl_status',
               'stage_flow', 'exclude_hourly'],
    'customers': ['id', 'name', 'total_spent', 'purchase_count'],
    'order_payments': ['id', 'order_id', 'amount', 'paid_at', 'plan_id'],
    'order_payment_plans': ['id', 'order_id', 'label', 'amount', 'status'],
    'order_images': ['id', 'order_id', 'image_url', 'show_in_gallery'],
    'settings': ['key', 'value'],
    'choice_items': ['id', 'kind', 'code', 'label'],
    'receipt_items': ['id', 'name', 'price', 'qty'],
    'receipt_templates': ['id', 'name', 'config_json'],
    'pricelist_items': ['id', 'category', 'name', 'price', 'price_max'],
    'pricelist_images': ['id', 'item_id', 'image_path'],
    'pricelist_categories': ['id', 'name', 'sort_order', 'visible'],
    'pricelist_presets': ['id', 'name', 'title', 'note', 'sort_order'],
    'reply_templates': ['id', 'group_name', 'title', 'content'],
    'order_templates': ['id', 'name', 'data_json'],
}

_READONLY_REASON: str | None = None     # 非空 = 只读模式（F2）


def set_readonly(reason: str | None) -> None:
    """进入/退出只读模式（F2 / D5）：非空即拒绝写入。"""
    global _READONLY_REASON
    _READONLY_REASON = reason
    if reason:
        logger.error('启动体检未通过，进入只读模式：%s', reason)


def is_readonly() -> str | None:
    """返回只读原因（None = 正常可写）。"""
    return _READONLY_REASON


def _db_dir() -> str:
    return os.path.dirname(os.path.abspath(DB_PATH)) or '.'


def _upgrade_work_dir() -> str:
    return os.path.join(_db_dir(), '.upgrade-work')


def copy_db_file(src: str, dst: str) -> None:
    """经 sqlite backup API 复制数据库（**含 WAL 已提交内容**）。

    Spec 43 D3：原实现 `shutil.copy2` 只复制主库文件，会丢掉未 checkpoint 的
    WAL 内容（Spec 41 授权修复正落在 WAL 中），备份/副本必须改用本函数。
    源库以只读方式打开，绝不写入源库。
    """
    src_conn = sqlite3.connect(f'file:{src}?mode=ro', uri=True)
    dst_conn = sqlite3.connect(dst)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def scan_invariants(db_path: str = None) -> tuple[dict, int]:
    """订单金额与状态不变量巡检（INV-1~8），返回 (违例字典, 订单数)。

    定义出处《现状与问题基线》第 8 章；口径修正见各分支注释（Spec 41 实证）。
    以只读模式打开；本函数是**唯一实现**（`tools/inv_check.py` 为 CLI 外壳）。
    """
    target = db_path or DB_PATH
    conn = sqlite3.connect(f'file:{target}?mode=ro', uri=True)
    try:
        conn.row_factory = sqlite3.Row
        orders = [dict(r) for r in conn.execute(f"""
            SELECT o.id, o.payment_mode, o.payment_status, o.current_stage, o.ddl_status,
                   o.is_archived, o.completed_at, o.income, o.deposit, o.balance,
                   o.discounted_income, o.platform_fee, o.actual_received,
                   COALESCE((SELECT ROUND(SUM(p.amount), 2) FROM order_payments p
                             WHERE p.order_id = o.id), 0) AS received
            FROM orders o WHERE {alive_orders_sql('o', db_path=target)}""").fetchall()]
        violations = {f'INV-{i}': [] for i in range(1, 9)}

        for o in orders:
            oid, st = o['id'], o['payment_status']
            rec, net = o['received'] or 0, o['actual_received'] or 0
            if abs(net - round((o['discounted_income'] or 0) - (o['platform_fee'] or 0), 2)) > 0.01:
                violations['INV-1'].append((oid, net, o['discounted_income'], o['platform_fee']))
            if abs((o['income'] or 0) - round((o['deposit'] or 0) + (o['balance'] or 0), 2)) > 0.01:
                violations['INV-2'].append((oid, o['income'], o['deposit'], o['balance']))
            if not (0 <= rec <= net + 0.01):
                violations['INV-3'].append((oid, rec, net))
            # INV-4 仅分期单（整单无流水判据，卡 204 实测：全量重判会错翻 59 单）
            if o['payment_mode'] == 'installment' and net > 0.01:
                refund = o['current_stage'] == 'cancelled'
                if not refund and st != 'waived':
                    if (st == 'settled') != (rec >= net - 0.01):
                        violations['INV-4'].append((oid, st, rec, net))
            if o['is_archived'] == 1:
                if o['completed_at'] is None:
                    violations['INV-5'].append((oid,))
                if st not in ('settled', 'waived'):
                    violations['INV-6'].append((oid, st))
            # INV-7：非标准阶段（如历史自造「中间」）一律非终态，跳过
            if o['current_stage'] in ('completed', 'cancelled') \
                    and (o['ddl_status'] or '') not in ('done', 'refund'):
                violations['INV-7'].append((oid, o['current_stage'], o['ddl_status']))
        # INV-8 依赖 order_payment_plans（Spec 37 新表）：**未迁移的老库没有该表**，
        # 直接查询会抛 OperationalError，使整库连巡检都跑不了（卡 210 实测：
        # 1.4.x 素材库 uv=0、无 plans 表）。缺表即跳过该条，而非崩溃。
        has_plans = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='order_payment_plans'").fetchone()
        has_plan_id = has_plans and any(
            r[1] == 'plan_id' for r in conn.execute(
                "PRAGMA table_info(order_payments)").fetchall())
        if has_plan_id:
            for r in [dict(x) for x in conn.execute("""
                    SELECT pl.id AS plan_id, pl.order_id FROM order_payment_plans pl
                    WHERE pl.status = 'settled' AND NOT EXISTS (
                        SELECT 1 FROM order_payments p WHERE p.plan_id = pl.id)""").fetchall()]:
                violations['INV-8'].append((r['order_id'], r['plan_id']))
        return violations, len(orders)
    finally:
        conn.close()


# Spec 84：订单体检 / 数据检查。硬错误复用 scan_invariants / check_schema 的结果
# （唯一真源），软警告为新增查询。只读，零写入（repair 才写，见 run_order_repairs）。

# 可自动修复的硬错误 key（判据：可逆重算 + 幂等 + 不改用户输入 + 有唯一正确解）。
_FIXABLE_KEYS = {
    'inv_1': 'recompute',    # 净额 ≠ 折后 − 手续费 → 重算金额派生
    'inv_2': 'recompute',    # 收入 ≠ 定金 + 尾款 → 重算金额派生
    'inv_5': 'fix_completed_at',  # 归档无 completed_at → 补时间
    'inv_7': 'recompute',    # 终态阶段但 ddl 非终态 → 重算 DDL 派生
    'ghost_none': 'clean_none',   # 字面 'None' 幽灵值 → 清洗（先备份）
    # Spec 85（卡 366）：软警告一键修复
    'settled_no_payment': 'auto_settle_payment',   # 整单已结算但无流水 → 补自动流水（同 _ensure_simple_settled_data）
    'payment_mode_invalid': 'normalize_payment_mode',  # payment_mode 非法枚举 → 归一 simple
}

# Spec 84 阶段 2：体检结果缓存（模块级，带 TTL）。角标/检查频繁调用时避免重复全量
# 跑 INV 扫描。写操作后必须失效（见 run_order_repairs）。
_HEALTH_CACHE: dict = {'report': None, 'ts': 0.0}
_HEALTH_CACHE_TTL = 30.0  # 秒；体检是重计算，30s 内复用可省大库全量扫描


def _health_cache_get() -> dict | None:
    """命中 TTL 内的缓存则返回报告，否则 None。"""
    if _HEALTH_CACHE['report'] is not None and (time.time() - _HEALTH_CACHE['ts']) < _HEALTH_CACHE_TTL:
        return _HEALTH_CACHE['report']
    return None


def _health_cache_set(report: dict) -> None:
    _HEALTH_CACHE['report'] = report
    _HEALTH_CACHE['ts'] = time.time()


def invalidate_health_cache() -> None:
    """写操作后使体检缓存失效（供 run_order_repairs 及外部写路径调用）。"""
    _HEALTH_CACHE['report'] = None
    _HEALTH_CACHE['ts'] = 0.0


def run_order_health(*, use_cache: bool = False) -> dict:
    """Spec 84：订单体检。返回 HealthReport：
      { generated_at, hard: {key: [items]}, soft: {key: [items]}, counts }

    硬错误 = scan_invariants 的 INV-1~8 + check_schema 的结构缺失（复用，不复制逻辑）；
    软警告 = 新增查询（流程归属漂移 / 同名流程 / 折扣取整漂移 / 费率快照漂移 / 幽灵值）。
    只读，零写入。items 项含 {order_id, project_name, detail, fixable}（软警告部分含该字段）。

    use_cache=True 时（角标端点用）命中 TTL 内缓存直接返回，省大库全量扫描。
    """
    if use_cache:
        cached = _health_cache_get()
        if cached is not None:
            return cached

    rep = {'generated_at': datetime.now().isoformat(timespec='seconds'),
           'hard': {}, 'soft': {}, 'counts': {'hard_count': 0, 'soft_count': 0}}

    # ── 硬错误：INV-1~8 ──
    violations, _order_count = scan_invariants()
    # INV key → 中文描述（供 UI 展示）
    inv_desc = {
        'INV-1': '应收净额 ≠ 折后金额 − 手续费（金额不一致）',
        'INV-2': '收入 ≠ 定金 + 尾款（金额不一致）',
        'INV-3': '已到账超出应收净额（超收）',
        'INV-4': '分期单已结算状态与到账不符',
        'INV-5': '已归档但缺少完成时间',
        'INV-6': '已归档但收款状态非「已结算/免收」',
        'INV-7': '已完成/已取消但交付状态未同步',
        'INV-8': '已核销约定缺少绑定流水',
    }
    # INV-x → fixable key 映射
    inv_fixable = {
        'INV-1': 'inv_1', 'INV-2': 'inv_2', 'INV-5': 'inv_5', 'INV-7': 'inv_7',
    }
    for inv_key, rows in violations.items():
        if not rows:
            continue
        # 'INV-1' -> 'inv_1'（下划线，与 _FIXABLE_KEYS / fix_key 对齐）
        key = inv_key.lower().replace('-', '_')
        items = []
        for row in rows:
            oid = row[0]
            o = get_order(oid)
            items.append({
                'order_id': oid,
                'project_name': (o.get('project_name') or '') if o else '',
                'detail': inv_desc.get(inv_key, inv_key),
                'fixable': inv_key in inv_fixable,
                'fix_key': inv_fixable.get(inv_key),
            })
        rep['hard'][key] = items

    # ── 硬错误：结构缺失（schem 不入 fixable，须走升级迁移）──
    missing = check_schema()
    if missing:
        rep['hard']['schema'] = [{
            'order_id': None, 'project_name': '',
            'detail': '；'.join(missing), 'fixable': False, 'fix_key': None,
        }]

    # ── 软警告 ──
    rep['soft'] = _order_health_soft_warnings()

    rep['counts']['hard_count'] = sum(len(v) for v in rep['hard'].values())
    rep['counts']['soft_count'] = sum(len(v) for v in rep['soft'].values())

    if use_cache:
        _health_cache_set(rep)
    return rep


def _order_health_soft_warnings() -> dict:
    """Spec 84：软警告查询（只读）。返回 {key: [items]}。

    软警告只提示、不强制写值；默认不计入红点（红点只看硬错误）。
    Spec 84 阶段 2：合并为**单次** `get_all_orders` 遍历（flow_orphan / discount_rounding_drift
    / ghost_none 三项共用同一批次），减少大库重复扫描。
    """
    soft = {}

    # 1) 同名流程（影响删除/迁移判定）
    flows = get_stage_flows()
    name_seen: dict[str, int] = {}
    dup_names = set()
    for f in flows:
        n = f.get('name', '')
        if n:
            name_seen[n] = name_seen.get(n, 0) + 1
            if name_seen[n] >= 2:
                dup_names.add(n)
    if dup_names:
        soft['flow_duplicate_name'] = [{
            'order_id': None, 'project_name': '',
            'detail': f'存在同名流程「{"、".join(sorted(dup_names))}」，删除/停用或迁移时可能误判（建议重命名）',
            # Spec 84 收尾：流程级警告的跳转入口（去设置页流程管理整理）
            'action': '/settings#panel=source',
        }]

    valid_flow_ids = {f.get('id') for f in _v1_flows_to_v2(flows)}
    default_rounding = get_vip_discount_rounding()
    orphan_items, drift_items, ghost_items = [], [], []
    # Spec 85（卡 365）：一致性类软警告（状态↔金额/枚举/归档）
    no_pay_items, mode_invalid_items, arch_stage_items, done_unarch_items, inst_noplan_items = [], [], [], [], []
    # 聚合前置：各单流水合计 + 约定数（一次查，供上面 5 项判断；只读）
    _flow_cnt: dict[int, float] = {}
    _plan_cnt: dict[int, int] = {}
    try:
        _c = get_db()
        for r in _c.execute("SELECT order_id, COALESCE(SUM(amount),0) AS s FROM order_payments GROUP BY order_id"):
            _flow_cnt[r['order_id']] = round(float(r['s'] or 0), 2)
        for r in _c.execute("SELECT order_id, COUNT(*) AS n FROM order_payment_plans GROUP BY order_id"):
            _plan_cnt[r['order_id']] = int(r['n'] or 0)
        _c.close()
    except Exception:
        pass
    _EPS = 0.01

    # 单次全量遍历：flow_orphan / discount_rounding_drift / ghost_none
    for o in get_all_orders(include_deleted=False):
        raw = o.get('stage_flow')
        fid = None
        if isinstance(raw, str) and raw:
            try:
                d = json.loads(raw)
                fid = d.get('flow_id') if isinstance(d, dict) else None
            except Exception:
                fid = None
        if fid and fid not in valid_flow_ids:
            orphan_items.append({
                'order_id': o.get('id'), 'project_name': o.get('project_name') or '',
                'detail': f'订单快照指向不存在的流程 {fid}（现按默认流程展示）',
            })

        if o.get('discount_pct') is not None:
            r = o.get('discount_rounding') or 'cent2'
            if r != default_rounding:
                drift_items.append({
                    'order_id': o.get('id'), 'project_name': o.get('project_name') or '',
                    'detail': f'折扣取整方式为「{r}」与当前默认「{default_rounding}」不一致（仅提示）',
                })

        # orders 表无 tags 列（tags 在 customers 表），只检 orders 真实文本列
        for field in ('notes', 'source', 'commission_type', 'platform_url', 'work_folder'):
            v = o.get(field)
            if isinstance(v, str) and v.strip() == 'None':
                ghost_items.append({
                    'order_id': o.get('id'), 'project_name': o.get('project_name') or '',
                    'detail': f'字段「{field}」存了字面 "None"（幽灵值）',
                    'field': field,
                })

        # ── Spec 85（卡 365）：一致性类软警告 ──
        oid = o.get('id')
        mode = o.get('payment_mode')
        ps = o.get('payment_status')
        stage = o.get('current_stage')
        arch = o.get('is_archived')
        net = round(float(o.get('actual_received') or 0), 2)
        flow = _flow_cnt.get(oid, 0.0)
        # 1) 整单 settled 但流水 < 应收净额（存量形态：已结算没流水）
        mode_norm = mode if mode in ('simple', 'installment') else 'simple'
        if mode_norm == 'simple' and ps == 'settled' and net > _EPS and flow < net - _EPS:
            no_pay_items.append({
                'order_id': oid, 'project_name': o.get('project_name') or '',
                'detail': f'已结算但无到账流水（到账 {flow:.2f} / 应收 {net:.2f}），请核对收款',
                'fixable': True, 'fix_key': 'settled_no_payment',
            })
        # 2) payment_mode 非法枚举（幽灵值，如 '0'）
        if mode is not None and mode not in ('simple', 'installment'):
            mode_invalid_items.append({
                'order_id': oid, 'project_name': o.get('project_name') or '',
                'detail': f'收款模式值「{mode}」非法（应为 simple/installment），建议归一为 simple',
                'fixable': True, 'fix_key': 'payment_mode_invalid',
            })
        # 3) 已归档但阶段非终态
        if arch == 1 and stage not in ('completed', 'cancelled'):
            arch_stage_items.append({
                'order_id': oid, 'project_name': o.get('project_name') or '',
                'detail': f'已归档但当前阶段是「{stage}」（非终态），请核对归档/阶段',
            })
        # 4) 阶段 completed 但未归档
        if stage == 'completed' and arch != 1:
            done_unarch_items.append({
                'order_id': oid, 'project_name': o.get('project_name') or '',
                'detail': '阶段已完成但未归档，请核对是否需要归档',
            })
        # 5) 分期单 settled 但无约定
        if mode == 'installment' and ps == 'settled' and _plan_cnt.get(oid, 0) == 0:
            inst_noplan_items.append({
                'order_id': oid, 'project_name': o.get('project_name') or '',
                'detail': '分期单已结算但没有任何收款约定，请核对',
            })

    if orphan_items:
        soft['flow_orphan'] = orphan_items
    if drift_items:
        soft['discount_rounding_drift'] = drift_items
    if ghost_items:
        soft['ghost_none'] = ghost_items
    # Spec 85：5 类一致性软警告
    if no_pay_items:
        soft['settled_no_payment'] = no_pay_items
    if mode_invalid_items:
        soft['payment_mode_invalid'] = mode_invalid_items
    if arch_stage_items:
        soft['archived_stage_mismatch'] = arch_stage_items
    if done_unarch_items:
        soft['completed_not_archived'] = done_unarch_items
    if inst_noplan_items:
        soft['installment_settled_no_plans'] = inst_noplan_items

    return soft


def run_order_repairs(fix_keys: list[str], order_ids: list[int] | None = None) -> tuple:
    """Spec 84：执行体检修复（仅可自动修复项）。返回 (ok, report) 或 (False, 原因)。

    判据（§4.2）：只修 _FIXABLE_KEYS 里的 key；修复 = 可逆重算/归一/清洗，不改用户输入。
    整批单事务；修复前先 `copy_db_file` 生成 `orders.pre-check-<ts>.db` 快照（可回滚）。
    order_ids 传空/None 时 = 修复该 key 命中的全部订单（由 health 报告反查）。
    """
    unknown = [k for k in fix_keys if k not in _FIXABLE_KEYS]
    if unknown:
        return (False, f'不可自动修复的项：{", ".join(unknown)}（仅支持可逆重算类）')

    # Spec 84 §5/§8 边界：只读模式或结构未就绪 → 拒绝修复（先解决结构/升级问题）
    ro = is_readonly()
    if ro:
        return (False, f'当前为只读模式（{ro}），暂不可执行修复')
    missing = check_schema()
    if missing:
        return (False, '数据库结构缺失，须先完成升级/迁移后再修复：' + '；'.join(missing))

    # 修复前快照（含 WAL）
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    snap_path = os.path.join(_db_dir(), f'orders.pre-check-{ts}.db')
    try:
        copy_db_file(DB_PATH, snap_path)
    except Exception as e:
        return (False, f'修复前快照生成失败（已中止，未改动数据）：{e}')

    fixed = 0
    failed = []
    # 目标订单集：显式传入 or 反查 health 报告
    if order_ids is None:
        rep = run_order_health()
        oid_set = set()
        for adj_key in fix_keys:
            if adj_key == 'inv_1':
                for it in rep['hard'].get('inv_1', []):
                    if it.get('order_id') is not None:
                        oid_set.add(it['order_id'])
                continue
            if adj_key == 'inv_2':
                for it in rep['hard'].get('inv_2', []):
                    if it.get('order_id') is not None:
                        oid_set.add(it['order_id'])
                continue
            if adj_key in ('inv_5', 'inv_7'):
                for it in rep['hard'].get(adj_key, []):
                    if it.get('order_id') is not None:
                        oid_set.add(it['order_id'])
                continue
            if adj_key == 'ghost_none':
                for it in rep['soft'].get('ghost_none', []):
                    if it.get('order_id') is not None:
                        oid_set.add(it['order_id'])
                continue
            # Spec 85：软警告修复的反查（settled_no_payment / payment_mode_invalid）
            if adj_key in ('settled_no_payment', 'payment_mode_invalid'):
                for it in rep['soft'].get(adj_key, []):
                    if it.get('order_id') is not None:
                        oid_set.add(it['order_id'])
                continue
        order_ids = sorted(oid_set)

    with transaction() as conn:
        for oid in order_ids:
            o = get_order(oid, conn=conn)
            if not o:
                failed.append((oid, '订单不存在'))
                continue
            try:
                need_recompute = any(_FIXABLE_KEYS[k] == 'recompute' for k in fix_keys)
                if need_recompute:
                    # 可逆重算（inv_1/2/7）：复用 recompute_order 的成熟管线
                    # （_calc_financials → _auto_calc_ddl_status → 状态重判 + 客户统计重算），
                    # 不改用户手填内容。注意 recompute_order 自开事务，不能嵌套本事务，
                    # 故这里不传 conn，让其自开（Spec 48 卡 226 同约束：重算在写事务内需
                    # 重算，但 recompute 已封装自开事务属性）——为规避嵌套，改为直接内联
                    # 等价步骤，保持本批单事务。
                    data = dict(o)
                    data = _calc_financials(data, conn=conn)
                    data = _auto_calc_ddl_status(data)
                    derived = _derived_fields(data, bump_updated_at=True)
                    set_clause = ', '.join([f"{k} = ?" for k in derived.keys()])
                    conn.execute(f"UPDATE orders SET {set_clause} WHERE id = ?",
                                 list(derived.values()) + [oid])
                if 'inv_5' in fix_keys and o.get('is_archived') and not o.get('completed_at'):
                    conn.execute("UPDATE orders SET completed_at = ? WHERE id = ?",
                                 (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), oid))
                if 'ghost_none' in fix_keys:
                    for field in ('notes', 'source', 'commission_type',
                                  'platform_url', 'work_folder'):
                        v = o.get(field)
                        if isinstance(v, str) and v.strip() == 'None':
                            conn.execute(f"UPDATE orders SET {field} = NULL WHERE id = ?", (oid,))
                # Spec 85（卡 366）/ 修复缺口：整单已结算但流水 < 净额 → 按差额补录。
                # 不能复用 _ensure_simple_settled_data：它按整额补，且「已有自动流水即跳过」，
                # 对已有部分流水（Δ < 净额）的存量单只会空跑 → 修复显示 0 项、告警不消失（实发 9 单）。
                if 'settled_no_payment' in fix_keys:
                    _health_fill_settled_gap(oid, conn)
                # Spec 85：payment_mode 非法枚举 → 归一 simple
                if 'payment_mode_invalid' in fix_keys:
                    if o.get('payment_mode') not in ('simple', 'installment'):
                        conn.execute("UPDATE orders SET payment_mode = 'simple' WHERE id = ?", (oid,))
                fixed += 1
            except Exception as e:
                failed.append((oid, str(e)))

    # 写操作后失效体检缓存，避免角标/检查读到修复前的旧报告
    invalidate_health_cache()

    return (True, {
        'fixed': fixed,
        'failed': failed,
        'snapshot_path': snap_path,
        'fix_keys': fix_keys,
    })


def check_schema(db_path: str = None) -> list:
    """结构体检（F2）：返回缺失项描述列表（空 = 结构齐备）。只读。"""
    target = db_path or DB_PATH
    conn = sqlite3.connect(f'file:{target}?mode=ro', uri=True)
    try:
        missing = []
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table, cols in EXPECTED_SCHEMA.items():
            if table not in tables:
                missing.append(f'缺少表 {table}')
                continue
            have = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
            lack = [c for c in cols if c not in have]
            if lack:
                missing.append(f'表 {table} 缺少列 {", ".join(lack)}')
        return missing
    finally:
        conn.close()


def _row_counts(db_path: str) -> dict:
    """计数快照（D9 计数守恒用）：订单 / 客户 / 收款笔 / 约定笔。只读。"""
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    try:
        def _n(sql):
            try:
                return conn.execute(sql).fetchone()[0]
            except sqlite3.Error:
                return None
        return {
            'orders': _n('SELECT COUNT(1) FROM orders'),
            'customers': _n('SELECT COUNT(1) FROM customers'),
            'payments': _n('SELECT COUNT(1) FROM order_payments'),
            'plans': _n('SELECT COUNT(1) FROM order_payment_plans'),
        }
    finally:
        conn.close()


def _validate_upgraded(work_path: str, before_counts: dict) -> list:
    """准入校验（D9）：返回问题列表（空 = 允许换入）。"""
    problems = []
    missing = check_schema(work_path)
    if missing:
        problems.append('结构体检未通过：' + '；'.join(missing))
    try:
        violations, _ = scan_invariants(work_path)
        inv = {k: len(v) for k, v in violations.items() if v}
        if inv:
            problems.append(f'INV 巡检有违例：{inv}')
    except sqlite3.Error as exc:
        problems.append(f'INV 巡检无法执行：{exc}')
    conn = sqlite3.connect(f'file:{work_path}?mode=ro', uri=True)
    try:
        integrity = conn.execute('PRAGMA integrity_check').fetchone()[0]
    finally:
        conn.close()
    if integrity != 'ok':
        problems.append(f'integrity_check = {integrity}')
    after = _row_counts(work_path)
    for key, val in before_counts.items():
        if val is None:
            continue
        now = after.get(key)
        if now is None or now < val:
            problems.append(f'计数不守恒：{key} {val} → {now}（升级后不得少于升级前）')
    return problems


def _write_failure_bundle(exc: BaseException, *, pre_backup: str, work_path: str,
                          stage: str, before_counts: dict, app_version: str,
                          data_dir_hint: str = None) -> dict:
    """失败现场包（D10）：日志 + 中文还原指引（原库保持未改动，失败副本保留）。

    data_dir_hint：原数据目录。迁移期 DB_PATH 可能指向工作副本，故日志与指引
    **必须**落在原数据目录（用户能找到的地方），不能跟着副本走。
    """
    import traceback
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_dir = os.path.join(data_dir_hint or _db_dir(), 'logs')
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f'upgrade-failed-{ts}.log')
    with open(log_path, 'w', encoding='utf-8') as f:
        f.write(f'=== 升级失败 {datetime.now().isoformat()} ===\n')
        f.write(f'目标版本: {app_version or "未知"}\n失败阶段: {stage}\n')
        f.write(f'升级前计数: {before_counts}\n')
        f.write(f'升级前备份: {pre_backup}\n失败副本: {work_path}\n')
        f.write(f'原数据文件: {os.path.abspath(DB_PATH)}（未改动）\n\n')
        traceback.print_exc(file=f)
    guide_path = os.path.join(data_dir_hint or _db_dir(), '升级失败-请先看我.txt')
    with open(guide_path, 'w', encoding='utf-8') as f:
        f.write(
            '升级失败 —— 请看这里\n'
            '=====================================\n\n'
            '一、你的数据没有丢\n'
            f'  原始数据文件（未被改动）：{os.path.abspath(DB_PATH)}\n'
            f'  升级前的备份：{pre_backup or "（未生成）"}\n\n'
            '二、想继续用原来的版本\n'
            '  下载安装原来的版本，直接打开即可。你的数据文件没有被修改过，\n'
            '  旧版本可以直接读取。\n\n'
            '三、想在新版本里恢复\n'
            f'  把上面的「升级前的备份」复制一份，改名为 orders.db，\n'
            f'  放到数据目录 {_db_dir()} 下（覆盖前可先留一份现在的 orders.db）；\n'
            '  或打开软件 → 设置 → 备份与恢复 → 选择该备份恢复。\n\n'
            '四、想反馈问题\n'
            f'  把日志文件 {log_path} 发给开发者即可。\n'
        )
    return {'log': log_path, 'guide': guide_path, 'work_copy': work_path,
            'pre_backup': pre_backup}


def _preupgrade_backup(app_version: str) -> str:
    """升级前备份（F1 / D2 / D3）：含 WAL 内容，命名带版本标记。返回备份路径。"""
    backup_dir = get_backup_dir()
    os.makedirs(backup_dir, exist_ok=True)
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    name = f'orders_backup_{ts}_pre-{app_version or "upgrade"}.db'.replace(' ', '')
    dst = os.path.join(backup_dir, name)
    copy_db_file(DB_PATH, dst)
    logger.info('F1 升级前备份完成：%s', ascii(dst))
    return dst


def _atomic_swap(work_path: str) -> str:
    """原子换入（D8 第 ⑤ 步）：原库 WAL 落盘 → 改名保留 → 副本换入。返回原库保留路径。

    调用前必须确保：所有连接已关闭、准入校验已通过。
    """
    conn = sqlite3.connect(DB_PATH)
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')   # 数据保全：WAL 内容并入主文件
    conn.close()
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    keep = os.path.join(_db_dir(), f'orders.pre-upgrade-{ts}.db')
    os.rename(DB_PATH, keep)
    _remove_sidecars_only(DB_PATH)     # 已改名主库遗留的 -wal/-shm，避免与新库混淆
    os.rename(work_path, DB_PATH)
    return keep


def _upgrade_with_swap(app_version: str, before_counts: dict) -> None:
    """副本迁移 + 校验通过后原子换入（D8）。任一步失败 → 抛 MigrationError。

    原库全程只读：迁移只在 `.upgrade-work/orders.db` 副本上进行，
    校验未通过绝不换入 → 失败时「从未升级过」，用户可直接退回旧版。
    """
    global DB_PATH
    _real_dir = _db_dir()          # 现场包必须落在原数据目录（迁移期 DB_PATH 会指向副本）
    pre_backup = ''
    work_dir = _upgrade_work_dir()
    os.makedirs(work_dir, exist_ok=True)
    work_path = os.path.join(work_dir, 'orders.db')
    if os.path.exists(work_path):
        os.remove(work_path)

    # ① 升级前备份（无回滚点则不迁移）
    try:
        pre_backup = _preupgrade_backup(app_version)
    except Exception as exc:
        raise MigrationError(f'升级前备份失败，已中止升级（数据未改动）：{exc}') from exc

    # ② 原库只读 → 建工作副本
    try:
        copy_db_file(DB_PATH, work_path)
    except Exception as exc:
        bundle = _write_failure_bundle(exc, pre_backup=pre_backup, work_path=work_path,
                                       stage='建工作副本', before_counts=before_counts,
                                       app_version=app_version,
                                       data_dir_hint=_real_dir)
        raise MigrationError(
            f'建立升级工作副本失败，原数据文件未改动。现场：{bundle}') from exc

    # ③ 在副本上跑全部迁移（临时把 DB_PATH 指向副本）
    original = DB_PATH
    DB_PATH = work_path
    try:
        try:
            _init_db_core()
            # Spec 56：阶段枚举编码化历史迁移——存量裸中文 current_stage → stg_NNN code，
            # 幂等（已是 code 跳过）、schema 零改动；先于数据重算层与准入校验。
            _migrate_stage_codes()
            # 第四层：数据重算层（Spec 43 §3.7）—— 必须在准入校验**之前**跑：
            # 老库的派生字段（如 ddl_status）可能从未计算，直接校验会被误判为
            # INV-7 违例而拒绝启动（实测：3 单 completed 且 ddl_status 为 NULL）。
            _c = get_db()
            try:
                _ids = [r[0] for r in _c.execute(
                    "SELECT id FROM orders ORDER BY id").fetchall()]
            finally:
                _c.close()      # Windows：换入前必须无句柄占用，否则 rename 失败
            # D11：升级不是用户编辑 → 不刷新 updated_at（保住列表排序与最后修改时间）
            if _ids:
                batch_recompute_orders(_ids, bump_updated_at=False)
        except MigrationError:
            raise
        except Exception as exc:
            raise MigrationError(f'迁移执行失败：{exc}') from exc

        # ④ 准入校验（D9）
        problems = _validate_upgraded(work_path, before_counts)
        if problems:
            raise UpgradeValidationError('升级结果未通过准入校验：' + '；'.join(problems))
    except BaseException as exc:
        # 保留字碰撞 / 准入校验未通过：都是「可预期的历史数据形态」而非程序故障
        # → 原样穿透，不写失败现场包、不包装成 MigrationError（由 init_db 捕获并
        # 降级提示，不阻断启动）。
        if isinstance(exc, (EnumCollisionError, UpgradeValidationError)):
            raise
        bundle = _write_failure_bundle(exc, pre_backup=pre_backup, work_path=work_path,
                                       stage='迁移/校验', before_counts=before_counts,
                                       app_version=app_version,
                                       data_dir_hint=_real_dir)
        if isinstance(exc, MigrationError):
            raise MigrationError(f'{exc} 现场：{bundle}') from exc
        raise
    finally:
        DB_PATH = original

    # ⑤ 原子换入（校验已通过；原库在此时才被改名保留）
    try:
        keep = _atomic_swap(work_path)
    except Exception as exc:
        bundle = _write_failure_bundle(exc, pre_backup=pre_backup, work_path=work_path,
                                       stage='原子换入', before_counts=before_counts,
                                       app_version=app_version,
                                       data_dir_hint=_real_dir)
        raise MigrationError(
            f'换入新库失败（原库仍在原位，可直接使用旧版）：{exc} 现场：{bundle}') from exc
    try:
        os.rmdir(work_dir)
    except OSError:
        pass
    _record_migration(f'upgrade-{app_version or "unknown"}')
    logger.info('升级完成并换入；原库保留为 %s', ascii(keep))


def _record_migration(name: str) -> None:
    """迁移留痕（F6 / D4：只记录，不参与判定）。"""
    try:
        conn = get_db()
        # 第三层：新表层（Spec 43 §3.6）—— 新表一律 CREATE TABLE IF NOT EXISTS，
        # 重复运行无副作用；留痕表只 INSERT OR IGNORE，绝不清空。
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                     "(name TEXT PRIMARY KEY, applied_at TEXT)")
        conn.execute("INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
                     (name, datetime.now().isoformat(timespec='seconds')))
        conn.commit()
        conn.close()
    except Exception as exc:
        logger.error('迁移留痕写入失败（不阻断）: %s', exc)


def _needs_upgrade(app_version: str) -> tuple[bool, list]:
    """只读检测是否需要升级：结构缺失 / 枚举未迁移 / 版本变化。"""
    reasons = []
    try:
        conn = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True)
    except sqlite3.Error as exc:
        return True, [f'无法打开数据库：{exc}']
    try:
        if check_schema(DB_PATH):
            reasons.append('结构缺失：' + '；'.join(check_schema(DB_PATH)))
        if conn.execute('PRAGMA user_version').fetchone()[0] < ENUM_CODE_MIGRATION_VERSION:
            reasons.append(f'枚举编码层未迁移（user_version < {ENUM_CODE_MIGRATION_VERSION}）')
        if app_version:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='last_launched_version'").fetchone()
            if row is None or row[0] != app_version:
                reasons.append(f'版本变化（上次 {row[0] if row else "无"} → {app_version}）')
    finally:
        conn.close()
    return bool(reasons), reasons


# ═══════════════════════════════════════════════════════════════════════
# Spec 43 §3.6 · 幂等收敛序列
# 用户可能跨版本跳级下载（1.4.x → 1.5.1），任一起点都必须收敛到同一 schema。
# 四层**全部幂等**：中途断电 / 强杀 → 重新运行从头重跑，不产生半成品（§3.9）。
#
#   第一层：加列层     —— 既有 16 处幂等 ALTER（能力检测：列已存在即跳过）
#   第二层：枚举编码层 —— M0-M18（user_version < 33 才跑，跑完写 user_version）
#   第三层：新表层     —— schema_migrations 等，一律 CREATE TABLE IF NOT EXISTS
#   第四层：数据重算层 —— batch_recompute_orders（派生字段补齐，必须**先于**准入校验）
#
# 层序不可交换：重算层在校验之后会把「老库从未计算过的派生字段」误判为 INV 违例。
# ═══════════════════════════════════════════════════════════════════════


def init_db(app_version: str = None):
    """启动入口：建表 + 迁移（幂等），并按 F1/F2/F4/D8 保障升级安全。

    Args:
        app_version: 当前程序版本（如 '1.5.1'）。传入后启用升级前备份与版本留痕；
            None = 工具/测试调用，跳过升级编排，仅执行幂等建表与迁移。

    Raises:
        MigrationError: 升级失败 → 调用方必须拒绝启动（F4 / D1）。
    """
    global DB_PATH
    exists = os.path.exists(DB_PATH)
    if not exists or app_version is None:
        _init_db_core()
        if app_version and exists:
            _record_migration(f'launch-{app_version}')
        _startup_schema_guard()
        return

    before_counts = _row_counts(DB_PATH)
    needs, reasons = _needs_upgrade(app_version)
    if not needs:
        _init_db_core()
        _startup_schema_guard()
        return

    logger.info('检测到需要升级：%s', '；'.join(reasons))
    try:
        _upgrade_with_swap(app_version, before_counts)
    except EnumCollisionError as _ce:
        # 保留字碰撞是「可预期的用户数据形态」而非程序故障 → **不阻断启动**。
        # 原库从未被改动（迁移在 .upgrade-work 副本上进行），直接以旧库继续启动；
        # 写标记 + 碰撞详情，界面横幅提示「升级未完成，请按指引处理」。
        logger.warning('升级因保留字碰撞未完成，降级正常启动：%s', _ce)
        _record_enum_collision(str(_ce))
        _startup_schema_guard()
        return
    except UpgradeValidationError as _ve:
        # 准入校验未通过（INV 违例等历史数据形态）同样是「可预期问题」而非程序故障
        # → **不阻断启动**：原库未被改动，以旧库继续启动 + 写标记 + 界面横幅提示。
        logger.warning('升级未通过准入校验，降级正常启动：%s', _ve)
        _record_upgrade_validation_failed(str(_ve))
        _startup_schema_guard()
        return
    # 换入后：写入版本键，确保下次启动不再重复升级
    try:
        conn = get_db()
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                     ('last_launched_version', app_version))
        # 升级成功提示标记（只弹一次）：app 首次加载时展示「已自动升级」提示，
        # 用户点「知道了」后清除本键（见 app.py 的 show_upgrade_notice 消费）。
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                     ('upgrade_notice_pending', app_version))
        # 碰撞已解决并成功升级 → 清掉旧的碰撞提示标记
        conn.execute("DELETE FROM settings WHERE key IN "
                     "('enum_collision_pending','enum_collision_detail')")
        # 准入校验未通过的标记同理（升级成功即已修复）
        conn.execute("DELETE FROM settings WHERE key IN "
                     "('upgrade_validation_failed','upgrade_validation_detail')")
        conn.commit()
        conn.close()
    except Exception as exc:
        raise MigrationError(f'写入版本标记失败：{exc}') from exc
    _startup_schema_guard()


def _record_enum_collision(detail: str) -> None:
    """记录「保留字碰撞导致升级未完成」的标记 + 详情（供界面横幅读取）。

    用 settings 键而非抛异常：碰撞是用户数据形态问题，不该阻断启动；
    用户处理完碰撞后，下次启动 _needs_upgrade 仍为真 → 会重试升级。
    """
    try:
        conn = get_db()
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                     ('enum_collision_pending', '1'))
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                     ('enum_collision_detail', detail or ''))
        conn.commit()
        conn.close()
    except Exception as exc:
        logger.error('记录枚举碰撞标记失败: %s', exc)


def _record_upgrade_validation_failed(detail: str) -> None:
    """记录「升级准入校验未通过」的标记 + 详情（供界面横幅读取）。

    与碰撞同构：可预期的历史数据形态问题，不阻断启动；用户处理后重启会重试升级。
    """
    try:
        conn = get_db()
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                     ('upgrade_validation_failed', '1'))
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                     ('upgrade_validation_detail', detail or ''))
        conn.commit()
        conn.close()
    except Exception as exc:
        logger.error('记录升级校验失败标记失败: %s', exc)


def _startup_schema_guard() -> None:
    """启动结构体检（F2 / D5）：缺失 → 只读模式（不退出，用户仍可查看）。"""
    try:
        missing = check_schema(DB_PATH)
    except sqlite3.Error as exc:
        set_readonly(f'无法执行结构体检：{exc}')
        return
    if missing:
        set_readonly('；'.join(missing))


def _init_db_core():
    """建表 + 索引（幂等）——原 `init_db` 实现本体。

    本函数可能被 `_upgrade_with_swap` 指向工作副本调用（D8），故内部只依赖
    模块级 `DB_PATH`，不得假设自己运行在真实库上；失败一律抛 `MigrationError`。
    """
    _SCHEMA_PROBE_CACHE.clear()   # Spec 58：加列后须重探测 deleted_at 是否就位
    conn = get_db()
    conn.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA foreign_keys=ON;

        CREATE TABLE IF NOT EXISTS customers (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            name            TEXT    NOT NULL UNIQUE,
            platform_url    TEXT,
            former_names    TEXT,                             -- 曾用名（逗号分隔，平台 ID 命中且改名时归档旧名）
            preferences     TEXT,
            notes           TEXT,
            tags            TEXT,
            total_spent     REAL    NOT NULL DEFAULT 0.0,
            purchase_count  INTEGER NOT NULL DEFAULT 0,
            created_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        CREATE TABLE IF NOT EXISTS orders (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id     INTEGER,
            project_name    TEXT    NOT NULL,
            source          TEXT    NOT NULL DEFAULT '米画师',
            is_commercial   INTEGER NOT NULL DEFAULT 0,
            commission_type TEXT,
            current_stage   TEXT    NOT NULL DEFAULT '待开始',
            ddl_status      TEXT    NOT NULL DEFAULT '正常',
            deposit         REAL    NOT NULL DEFAULT 0.0,
            balance         REAL    NOT NULL DEFAULT 0.0,
            platform_fee    REAL    NOT NULL DEFAULT 0.0,
            platform_fee_pct REAL,                          -- 手续费率快照 %（P19-F9：落库不回算，与设置页费率脱钩）
            income          REAL    NOT NULL DEFAULT 0.0,
            actual_received  REAL   NOT NULL DEFAULT 0.0,
            payment_status  TEXT    NOT NULL DEFAULT '未收款',
            is_archived     INTEGER NOT NULL DEFAULT 0,
            is_repeat       INTEGER NOT NULL DEFAULT 0,
            repeat_count    INTEGER NOT NULL DEFAULT 0,
            notes           TEXT,
            custom_color    TEXT,                             -- 日历自定义颜色 #RRGGBB
            platform_url    TEXT,                             -- 米画师项目链接
            work_folder     TEXT,                             -- 工作文件夹本地路径（如 E:\\项目\\xxx）
            page_deadline   TEXT,                             -- 页面截稿日（参考）
            image_url       TEXT,                             -- 作品预览图 URL（/uploads/orders/<id>/preview.webp）
            image_path      TEXT,                             -- 原图相对路径（orders/<id>/original<ext>）
            has_image       INTEGER NOT NULL DEFAULT 0,       -- 是否有作品图片
            completed_at    TEXT,                             -- 实际完成归档时间（P15a 统计口径）
            is_overdue      INTEGER NOT NULL DEFAULT 0,       -- 是否逾期完成（P15b）
            estimated_hours REAL,                             -- 预估工时（小时，P20b 时薪）
            work_hours      REAL,                             -- 实际工时（小时，P20b 时薪）
            exclude_hourly  INTEGER NOT NULL DEFAULT 0,       -- 不参与时薪统计（P20b 单订单排除）
            scheduled_start TEXT,
            scheduled_end   TEXT,
            sort_order      INTEGER NOT NULL DEFAULT 0,
            stage_flow      TEXT,                             -- 本单阶段流程快照 JSON（Spec12 阶段进度可视化）
            payment_mode    TEXT    NOT NULL DEFAULT 'simple', -- 收款模式 simple=整单/installment=分期（Spec26）
            created_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE SET NULL
        );

        CREATE INDEX IF NOT EXISTS idx_orders_customer    ON orders(customer_id);
        CREATE INDEX IF NOT EXISTS idx_orders_stage       ON orders(current_stage);
        CREATE INDEX IF NOT EXISTS idx_orders_scheduled   ON orders(scheduled_start, scheduled_end);
        CREATE INDEX IF NOT EXISTS idx_orders_sort        ON orders(sort_order);
        CREATE INDEX IF NOT EXISTS idx_orders_archived    ON orders(is_archived);
        -- P19-F10：统计高频 WHERE 列索引（收入按 payment_status、归档月统计按 completed_at）；
        -- is_archived 已有单列索引，本地行数量级下复合索引收益不明显，取舍不加（注释备案）。
        CREATE INDEX IF NOT EXISTS idx_orders_completed_at   ON orders(completed_at);
        CREATE INDEX IF NOT EXISTS idx_orders_payment_status ON orders(payment_status);

        -- 订单多图表（P15d 一对多；orders 单图三列保留为封面兼容）
        CREATE TABLE IF NOT EXISTS order_images (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id    INTEGER NOT NULL,
            image_url   TEXT,                                 -- 预览图路径 /uploads/orders/<id>/imgs/<key>/preview.webp
            image_path  TEXT,                                 -- 原图相对路径 orders/<id>/imgs/<key>/original<ext>
            sort_order  INTEGER NOT NULL DEFAULT 0,
            show_in_gallery INTEGER NOT NULL DEFAULT 1,        -- Spec 38 画廊逐图开关（1=画廊展示）
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_order_images_order ON order_images(order_id, sort_order);

        -- 设置表（键值对存储主题色等配置）
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        -- 订单模板表（P18-F3：可复用字段快照，不污染 orders 表）
        CREATE TABLE IF NOT EXISTS order_templates (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT    NOT NULL,
            data_json   TEXT    NOT NULL,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        -- 回复模板表（Spec 22 / 002 小工具：类剪贴板话术库，分组管理）
        CREATE TABLE IF NOT EXISTS reply_templates (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            group_name  TEXT    NOT NULL DEFAULT '未分组',
            title       TEXT    NOT NULL,
            content     TEXT    NOT NULL,
            sort_order  INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        -- 价目表项目表（Spec 22 / 003 小工具：菜单式价目）
        CREATE TABLE IF NOT EXISTS pricelist_items (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            category           TEXT    NOT NULL DEFAULT '默认',
            name               TEXT    NOT NULL,
            price              REAL    NOT NULL DEFAULT 0,
            price_max          REAL,                          -- 价格上限（2026-08-12 UX 改造：可选，>price 时展示区间）
            unit               TEXT    NOT NULL DEFAULT '',
            description        TEXT    NOT NULL DEFAULT '',
            example_image_path TEXT,                         -- 旧单例图列（已迁移 pricelist_images，仅为迁移源保留）
            sort_order         INTEGER NOT NULL DEFAULT 0,
            created_at         TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at         TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        -- 价目表例图表（2026-08-12 UX 改造：多例图最多 3 张，对齐 P15d order_images 模式）
        CREATE TABLE IF NOT EXISTS pricelist_images (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id     INTEGER NOT NULL,
            image_path  TEXT,                                 -- 预览图相对路径 pricelist/<iid>/preview_<key>.webp
            sort_order  INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY (item_id) REFERENCES pricelist_items(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_pricelist_images_item ON pricelist_images(item_id, sort_order);

        -- 价目表分类表（2026-12-23）：独立于项目存在，允许「空分类」先建后填内容；
        -- visible=1 显示在预览成品 / 编辑看板（hidden 仅编辑看板可见，预览不出现）。幂等。
        -- 2026-12-23 多预设：唯一约束为「预设内同名不重复」（原 name UNIQUE 全局唯一已改
        -- 为复合唯一索引 idx_pricelist_categories_preset_name）。
        CREATE TABLE IF NOT EXISTS pricelist_categories (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT    NOT NULL,
            sort_order  INTEGER NOT NULL DEFAULT 0,
            visible     INTEGER NOT NULL DEFAULT 1,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            preset_id   INTEGER
        );

        -- 价目表预设表（2026-12-23，多份价目表：私用 / 商用 / 暑期特惠 …）：
        -- 一份预设 = 一张独立价目表（标题 / 附注），分类与项目使用 preset_id 归属。
        -- 描述列 title/note 存在此表；settings.pricelist_meta 保留兼容（默认预设的旧值迁入）。
        CREATE TABLE IF NOT EXISTS pricelist_presets (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT    NOT NULL,
            title       TEXT    NOT NULL DEFAULT '',
            note        TEXT    NOT NULL DEFAULT '',
            sort_order  INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );
        -- 预设归属列索引在 init 迁移段加列后再建（老库此时可能还没有 preset_id 列）

        -- 小票制品表（Spec 23 小票打印机：parent_id 自引用主子嵌套；NULL=主项，非空=附加服务子行）
        CREATE TABLE IF NOT EXISTS receipt_items (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT    NOT NULL,
            price      REAL    NOT NULL DEFAULT 0,   -- 主项单价；附加子行=单项加价金额
            qty        REAL    NOT NULL DEFAULT 1,
            parent_id  INTEGER REFERENCES receipt_items(id) ON DELETE CASCADE,
            is_gift    INTEGER NOT NULL DEFAULT 0,   -- 1=赠品（划线价，计 0）
            multiplier     REAL    NOT NULL DEFAULT 1.0,   -- 单品倍率（商用×2/买断×3，Spec 24）
            mult_label     TEXT    NOT NULL DEFAULT '',    -- 倍率标签（商用/买断，小票角标）
            discount_type  TEXT    NOT NULL DEFAULT 'none',-- 单品折扣形态 none/amount/rate
            discount_value REAL    NOT NULL DEFAULT 0,     -- 金额 或 中文折数（8.8 折）
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        -- 小票样式模板表（Spec 23：config_json 只存样式与文案，D14 不存制品/计算参数）
        CREATE TABLE IF NOT EXISTS receipt_templates (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT    NOT NULL,
            config_json TEXT    NOT NULL,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at  TEXT    NOT NULL DEFAULT (datetime('now','localtime'))
        );

        -- 分期收款流水表（Spec 26：1:N 收款事件流，一笔一行；到账即计入月度收入）
        CREATE TABLE IF NOT EXISTS order_payments (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id   INTEGER NOT NULL,
            paid_at    TEXT    NOT NULL,                       -- 到账日期 YYYY-MM-DD（月度归属依据）
            amount     REAL    NOT NULL CHECK(amount >= 0),    -- 到卡净额（抽成订单级一次，D1）
            note       TEXT,                                   -- 备注（定金/阶段款/尾款，可选）
            created_at TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            sort_order INTEGER,                                -- Spec 79：用户拖动排序（NULL=未手动，按默认顺序）
            FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_payments_order   ON order_payments(order_id);
        CREATE INDEX IF NOT EXISTS idx_payments_paid_at ON order_payments(paid_at);

        -- 收款约定表（Spec 37：1:N「约定的笔」，是计划不是钱；与到账流水一一绑定）
        -- 无到期概念：expected_month 仅记录客户口述的回款月份，不参与任何逾期判定（D1/D4）
        CREATE TABLE IF NOT EXISTS order_payment_plans (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id       INTEGER NOT NULL,
            label          TEXT    NOT NULL DEFAULT '尾款',
            amount         REAL    NOT NULL CHECK(amount >= 0),
            expected_month TEXT,                                    -- 'YYYY-MM'，空=未给出
            status         TEXT    NOT NULL DEFAULT 'pending',      -- pending 未收 / settled 已收
            settled_at     TEXT,                                    -- 核销日 = 绑定到账的 paid_at
            created_at     TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            sort_order     INTEGER,                                 -- Spec 79：用户拖动排序（NULL=未手动，按默认顺序）
            FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_plans_order  ON order_payment_plans(order_id);
        CREATE INDEX IF NOT EXISTS idx_plans_status ON order_payment_plans(status, order_id);

        -- 费用调整明细（Spec 48 阶段 0 / D5 双向 × D6 三形式 × D9 改期关联）
        -- D13「只加不改」：orders 表现有金额列一律不动，变更增量只落本表。
        -- 状态机 planned → executed | cancelled；**仅 executed 进入金额公式**（阶段 1 接入）。
        CREATE TABLE IF NOT EXISTS order_fee_adjustments (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id      INTEGER NOT NULL,
            direction     TEXT    NOT NULL,   -- 'add' 客户违约加钱 | 'sub' 画师违约减钱（D5）
            adjust_type   TEXT    NOT NULL,   -- 'fixed' 定额 | 'percent' 整单百分比折扣 | 'gift' 赠图（D6）
            amount        REAL,               -- fixed 用：金额（>0）
            rate          REAL,               -- percent 用：折扣率（0~1，>0）
            breach_party  TEXT,               -- 'client' 客户违约 | 'artist' 画师违约
            reason        TEXT,
            reschedule_id INTEGER,            -- 关联改期记录（可空）
            status        TEXT    NOT NULL DEFAULT 'planned',  -- planned / executed / cancelled
            created_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            sort_order    INTEGER,                             -- Spec 79：用户拖动排序（NULL=未手动，按默认顺序）
            FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_fee_adj_order  ON order_fee_adjustments(order_id, status);
        CREATE INDEX IF NOT EXISTS idx_fee_adj_rs     ON order_fee_adjustments(reschedule_id);

        -- 改期历史（Spec 48 阶段 0 / D9：每一次改期全部留痕，违约方向可追溯）
        CREATE TABLE IF NOT EXISTS order_reschedules (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id     INTEGER NOT NULL,
            old_deadline TEXT    NOT NULL,   -- 原期限
            new_deadline TEXT    NOT NULL,   -- 新期限
            reason       TEXT,
            breach_party TEXT,               -- 'client' 客户违约 | 'artist' 画师违约
            created_at   TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_resched_order ON order_reschedules(order_id);

        -- 差额并入留痕（Spec 48 阶段 3 / G2-② = B：已执行「加钱」调整的差额
        -- 自动并入尾款收款计划；adjustment_id 唯一 = 幂等锚点，重复执行不叠加）。
        -- D13「只加不改」：纯增量新表，不改 orders 与 order_payment_plans 结构。
        CREATE TABLE IF NOT EXISTS order_fee_adjustment_plans (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            adjustment_id INTEGER NOT NULL UNIQUE,   -- 一笔调整至多一条并入记录（幂等）
            order_id      INTEGER NOT NULL,
            plan_id       INTEGER NOT NULL,          -- 差额并入的尾款计划
            amount        REAL    NOT NULL,          -- 当前已并入该计划的差额（随调整金额同步）
            created_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY(adjustment_id) REFERENCES order_fee_adjustments(id) ON DELETE CASCADE,
            FOREIGN KEY(plan_id) REFERENCES order_payment_plans(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_fee_adj_plan_order ON order_fee_adjustment_plans(order_id);
    """)

    # ── 第一层：加列层（Spec 43 §3.6）───────────────────────────────────
    # 以下全部 ALTER 均为幂等 ADD COLUMN（能力检测：列已存在即跳过，不做 DROP/RENAME）。
    # Spec 37：order_payments 绑定约定列（D5 一一绑定；NULL=自由流水不绑约定）。幂等。
    try:
        conn.execute("ALTER TABLE order_payments ADD COLUMN plan_id INTEGER")
    except Exception:
        pass  # 列已存在

    # Spec 79：三张收款项表加 sort_order（用户拖动排序）；幂等 ALTER。
    # NULL = 未手动排序（走原默认顺序：约定/调整按 id、流水按到账日）；用户拖动后才写 1..N。
    for _alter_sql in (
        "ALTER TABLE order_payment_plans ADD COLUMN sort_order INTEGER",
        "ALTER TABLE order_payments ADD COLUMN sort_order INTEGER",
        "ALTER TABLE order_fee_adjustments ADD COLUMN sort_order INTEGER",
    ):
        try:
            conn.execute(_alter_sql)
        except Exception:
            pass  # 列已存在

    # Spec 87：order_payment_plans 加 plan_kind（约定结构角色：deposit/balance/custom）。
    # 幂等 ADD COLUMN；不加 NOT NULL/DEFAULT（历史数据留 NULL，读取时惰性推导）。
    # 这是「英文 code 取代中文 label 硬匹配」的载体——新写入必须显式写 plan_kind。
    try:
        conn.execute("ALTER TABLE order_payment_plans ADD COLUMN plan_kind TEXT")
    except Exception:
        pass  # 列已存在
    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_plans_kind "
            "ON order_payment_plans(order_id, plan_kind)")
    except Exception:
        pass  # 索引创建失败不阻断启动

    # Spec 24 小票计算模型重设计：receipt_items 补齐单品倍率/折扣列（新建库已在建表时定义，此处幂等）
    for col, decl in (
        ('multiplier', 'REAL NOT NULL DEFAULT 1.0'),
        ('mult_label', "TEXT NOT NULL DEFAULT ''"),
        ('discount_type', "TEXT NOT NULL DEFAULT 'none'"),
        ('discount_value', 'REAL NOT NULL DEFAULT 0'),
    ):
        try:
            conn.execute(f"ALTER TABLE receipt_items ADD COLUMN {col} {decl}")
        except Exception:
            pass  # 列已存在

    # 写入默认设置（仅当不存在时）
    _ensure_default_settings(conn)

    # Spec 33 卡 159：来源/稿件类别稳定 ID 表 + 幂等播种。
    # 卡 168 起 `source_list`/`commission_type_list` 不再是默认键，只可能以「未迁移库
    # 的用户原序」形式存在，seed 读得到就用、读不到就用 choice_items.sort_order。
    # 失败仅记日志不阻断启动（seed 是增量能力，老路径有 settings 兜底）。
    try:
        seed_choice_items(conn)
        conn.commit()
    except Exception as e:
        logger.error('choice_items 播种失败（不阻断启动，读路径回退 settings）：%s', e)

    # 迁移：为旧数据库补齐后续新增列（新建库已在 CREATE TABLE 中定义，此处幂等）
    for col in ('custom_color', 'platform_url', 'work_folder', 'page_deadline', 'image_url', 'image_path'):
        try:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {col} TEXT")
        except Exception:
            pass  # 列已存在
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN has_image INTEGER NOT NULL DEFAULT 0")
    except Exception:
        pass  # 列已存在
    # P19-F4 幽灵收款状态归一：历史默认值「待收款」及数字/空串污染 → 锁定值。幂等。
    # 目标值随枚举迁移态切换：未迁移写中文旧标签（留给迁移引擎转码），已迁移写 code。
    # 硬约束：迁移前绝不能写 code——否则旧库被提前改成半 code 状态，迁移闸门 M0 会把
    # 这些 code 误判成「用户自定义值与系统 code 重名」而永久中止迁移（卡 167 实测）。
    _ghost_paid = 'unpaid' if _enum_codes_migrated(conn) else '未收款'
    try:
        conn.execute(
            "UPDATE orders SET payment_status=? WHERE payment_status IN ('待收款','0','') "
            "OR payment_status = 0 OR payment_status IS NULL", (_ghost_paid,))
    except Exception:
        pass
    # Spec33 M19 常态守卫（非一次性）：把命中冻结表已知旧值的行归一到 code。
    # 只认 LEGACY_LABEL_TO_CODE 已知旧值，绝不猜测；天然幂等（code 值不命中 WHERE）。
    # 同理只在 code 空间（user_version>=33）才允许跑：未迁移的老库由迁移引擎 M1-M5 负责转码。
    if _enum_codes_migrated(conn):
        try:
            _m19_normalize_enum_columns(conn)
        except Exception as e:
            logger.error('M19 枚举列归一守卫失败: %s', e)
        try:
            _m20_retire_debt_status(conn)
        except Exception as e:
            logger.error('M20 欠款状态退役迁移失败: %s', e)
    # P15a 迁移：完成归档时间与逾期标记
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN completed_at TEXT")
    except Exception:
        pass  # 列已存在
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN is_overdue INTEGER NOT NULL DEFAULT 0")
    except Exception:
        pass  # 列已存在
    # Spec 58（A15 软删除与回收站）：删除标记与删除原因。**NULL = 未删除**。
    # 本段只做加列，不改任何查询与删除逻辑 —— 存量行为零变化（删除仍为物理删除）；
    # 过滤改造与回收站界面属阶段 1 起，须与软删除改造**同批交付**，避免出现
    # 「已删除订单仍出现在列表中」的坏中间态。
    for _c in ('deleted_at', 'delete_reason'):
        try:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {_c} TEXT")
        except Exception:
            pass  # 列已存在
    # P19-F1 历史回填：已归档但缺完成时间的旧记录，scheduled_end 优先、updated_at 兜底；
    # 并同步回填 is_overdue（完成日晚于排期截止日 → 1）。幂等：仅处理 completed_at IS NULL / is_overdue=0 的行。
    try:
        conn.execute("""
            UPDATE orders
            SET completed_at = COALESCE(NULLIF(scheduled_end, ''), substr(updated_at, 1, 10))
            WHERE is_archived = 1 AND completed_at IS NULL
        """)
        conn.execute("""
            UPDATE orders
            SET is_overdue = 1
            WHERE is_archived = 1 AND is_overdue = 0
              AND scheduled_end IS NOT NULL AND scheduled_end != ''
              AND substr(completed_at, 1, 10) > scheduled_end
        """)
    except Exception:
        pass
    for col in ('tags', 'former_names'):
        try:
            conn.execute(f"ALTER TABLE customers ADD COLUMN {col} TEXT")
        except Exception:
            pass

    # 2026-08-12 价目表 UX 改造：price_max 可选列（价格区间）+ 旧单例图列回填多图表。幂等。
    try:
        conn.execute("ALTER TABLE pricelist_items ADD COLUMN price_max REAL")
    except Exception:
        pass  # 列已存在
    try:
        conn.execute("""
            INSERT INTO pricelist_images (item_id, image_path, sort_order)
            SELECT p.id, p.example_image_path, 0
            FROM pricelist_items p
            WHERE p.example_image_path IS NOT NULL AND p.example_image_path != ''
              AND NOT EXISTS (SELECT 1 FROM pricelist_images pi WHERE pi.item_id = p.id)
        """)
    except Exception:
        pass

    # 2026-12-23 价目表分类表（pricelist_categories）：
    # 把项目里出现过的分类播种为正式分类行（幂等：仅补缺，不改已有行的排序/显隐）。
    # 用户自定义顺序（settings.pricelist_category_order）迁移为各行的 sort_order。
    try:
        _seed_pricelist_categories(conn)
    except Exception as e:
        logger.error('价目表分类播种失败（不阻断启动）：%s', e)

    # 2026-12-23 价目表预设（多份价目表）：预设表 + 归属列（幂等加列，已有数据归默认预设）。
    try:
        for _c, _decl in (('preset_id', 'INTEGER'),):
            for _tbl in ('pricelist_items', 'pricelist_categories'):
                try:
                    conn.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_c} {_decl}")
                except Exception:
                    pass  # 列已存在
        _seed_pricelist_presets(conn)
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pricelist_items_preset "
                         "ON pricelist_items(preset_id, category, sort_order)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pricelist_categories_preset "
                         "ON pricelist_categories(preset_id, sort_order)")
        except Exception:
            pass
    except Exception as e:
        logger.error('价目表预设播种失败（不阻断启动）：%s', e)

    # P15d 回填：已有单图（has_image=1 且有 image_url）但 order_images 尚无记录的订单，
    # 将其封面图作为首图导入多图表（幂等：仅当该订单在 order_images 中无记录时插入）
    try:
        conn.execute("""
            INSERT INTO order_images (order_id, image_url, image_path, sort_order)
            SELECT o.id, o.image_url, o.image_path, 0
            FROM orders o
            WHERE o.has_image = 1 AND o.image_url IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM order_images oi WHERE oi.order_id = o.id)
        """)
    except Exception:
        pass

    # P19-F8 复购派生视图化：读取路径改查询时计算（_apply_repeat_for_rows），写入路径停更；
    # 两列暂留不删（spec 11 §7，两个版本后评估删除），此处按新口径（同客户他单、排除退单
    # 终态、排除本单）幂等回填，防旧版本回滚读到腐烂值。
    try:
        _refund = get_refund_stage()
        conn.execute("""
            UPDATE orders SET
              repeat_count = (SELECT COUNT(*) FROM orders o2
                              WHERE o2.customer_id = orders.customer_id
                                AND o2.id != orders.id AND o2.current_stage != ?),
              is_repeat = CASE WHEN (SELECT COUNT(*) FROM orders o2
                              WHERE o2.customer_id = orders.customer_id
                                AND o2.id != orders.id AND o2.current_stage != ?) > 0
                          THEN 1 ELSE 0 END
        """, (_refund, _refund))
    except Exception:
        pass

    # P19-F9 费率快照：新增 orders.platform_fee_pct 并按当前来源费率回填。
    # 口径：平台来源 → 设置键 default_fee_<source>（缺省 5.0，与订单表单默认值一致）；
    #       直接来源/无来源 → 0（无手续费语义）。幂等：仅处理 platform_fee_pct IS NULL 的行
    #       （列可 NULL，回填一次性覆盖全库；对账 SQL 见 spec 11 §6）。
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN platform_fee_pct REAL")
    except Exception:
        pass  # 列已存在
    try:
        _fee_kv = {
            r[0]: r[1] for r in conn.execute(
                "SELECT key, value FROM settings WHERE key LIKE 'default_fee_%' OR key = 'platform_sources'"
            ).fetchall()
        }
        _plats = {x.strip() for x in (_fee_kv.get('platform_sources') or '米画师,B站工坊,画加').split(',') if x.strip()}
        # 顺序：先按平台来源费率回填 NULL 行，再把剩余 NULL（直接来源/无来源）兜底置 0。
        for _src in _plats:
            try:
                _pct = float(_fee_kv.get(f'default_fee_{_src}', '5') or 5)
            except (TypeError, ValueError):
                _pct = 5.0
            conn.execute(
                "UPDATE orders SET platform_fee_pct = ? WHERE platform_fee_pct IS NULL AND source = ?",
                (_pct, _src)
            )
        conn.execute("UPDATE orders SET platform_fee_pct = 0 WHERE platform_fee_pct IS NULL")
    except Exception:
        pass

    # Spec 87 方向 B：平台留档金额（平台单：留在平台走手续费的部分；其余为线下私转 0 手续费）。
    # NULL = 未使用拆分（旧口径：手续费基数 = 折后总额），老数据零影响。幂等 ADD COLUMN。
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN platform_amount REAL")
    except Exception:
        pass  # 列已存在

    # P20b 时薪迁移：预估/实际工时 + 单订单排除标记（新建库已在 CREATE TABLE 中定义，此处幂等）
    for col in ('estimated_hours REAL', 'work_hours REAL'):
        try:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {col}")
        except Exception:
            pass  # 列已存在
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN exclude_hourly INTEGER NOT NULL DEFAULT 0")
    except Exception:
        pass  # 列已存在

    # Spec12 阶段流程快照：orders.stage_flow TEXT（本单阶段流程 JSON，详见 get_stage_flows）
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN stage_flow TEXT")
    except Exception:
        pass  # 列已存在

    # Spec19 VIP 折扣：customers 加 is_vip/discount_pct；orders 加 discount_pct/discounted_income。
    # 口径：discount_pct = 折后应收百分比（88 = 88 折），NULL = 不打折（D1/D2）；
    # discounted_income = 折后金额落库（无折扣 = income），保证折/费可审计（D5）。
    # 回填：存量订单折后 = 原价（一次性覆盖全库 NULL；幂等仅处理 NULL 行）。
    for col in ('is_vip INTEGER NOT NULL DEFAULT 0', 'discount_pct REAL'):
        try:
            conn.execute(f"ALTER TABLE customers ADD COLUMN {col}")
        except Exception:
            pass  # 列已存在
    for col in ('discount_pct REAL', 'discounted_income REAL'):
        try:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {col}")
        except Exception:
            pass  # 列已存在
    try:
        conn.execute("UPDATE orders SET discounted_income = income WHERE discounted_income IS NULL")
    except Exception:
        pass
    # Spec 83：折扣取整方式（订单级快照，缺省 cent2 = 与 Spec19 现值逐位一致）
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN discount_rounding TEXT NOT NULL DEFAULT 'cent2'")
    except Exception:
        pass  # 列已存在

    # Spec26 分期收款：orders 加收款模式列（simple=整单默认 / installment=分期流水）。
    # 老订单全部 simple，行为与统计逐位不变（spec §3.2 语义冻结；新建库建表时已含，老库走此迁移）。
    try:
        conn.execute("ALTER TABLE orders ADD COLUMN payment_mode TEXT NOT NULL DEFAULT 'simple'")
    except Exception:
        pass  # 列已存在

    # Spec 38 画廊逐图开关：order_images 加 show_in_gallery 列（1=画廊展示）。
    # 一次性回填与 ALTER 成功绑定在同一 try/else 内（Q10 只保留原封面可见）：
    # 列已存在 → ALTER 失败 → 回填不再执行 → 不覆盖用户后续勾选值（幂等）。
    try:
        conn.execute("ALTER TABLE order_images ADD COLUMN"
                     " show_in_gallery INTEGER NOT NULL DEFAULT 1")
    except Exception:
        pass  # 列已存在（新建库建表时已含 / 已迁移过）
    else:
        try:
            conn.execute("UPDATE order_images SET show_in_gallery = 0")
            conn.execute("""UPDATE order_images SET show_in_gallery = 1
                            WHERE EXISTS (SELECT 1 FROM orders o
                                          WHERE o.id = order_images.order_id
                                            AND o.image_url = order_images.image_url)""")
            conn.execute("""UPDATE order_images SET show_in_gallery = 1
                            WHERE id = (SELECT g3.id FROM order_images g3
                                        WHERE g3.order_id = order_images.order_id
                                        ORDER BY g3.sort_order, g3.id LIMIT 1)
                              AND NOT EXISTS (SELECT 1 FROM order_images v
                                              WHERE v.order_id = order_images.order_id
                                                AND v.show_in_gallery = 1)""")
        except Exception as e:
            logger.error('Spec38 show_in_gallery 回填失败: %s', e, exc_info=True)

    conn.commit()
    conn.close()

    # ── 第二层：枚举编码层（Spec 43 §3.6）───────────────────────────────
    # ═══ Spec 33 卡 165：幂等自动迁移引擎（M0-M18）═══
    # 插入位置硬约束：_ensure_default_settings + 所有 ALTER TABLE 之后、累计消费重算之前
    try:
        _chk = sqlite3.connect(DB_PATH)
        _need_mig = not _enum_codes_migrated(_chk)
        _chk.close()
    except Exception as exc:
        # F4（Spec 43 D1）：禁止静默降级 —— 探测失败即无法判定迁移需求，必须拒绝启动
        raise MigrationError(f'枚举迁移状态探测失败：{exc}')
    if _need_mig:
        import shutil as _shutil
        _bak = DB_PATH.replace('orders.db', 'orders.pre-v1.5.0.db')
        try:
            # D13：WAL checkpoint → rename 原文件永久保留
            _c = sqlite3.connect(DB_PATH)
            _c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            _c.close()
            if not os.path.exists(_bak):
                _shutil.move(DB_PATH, _bak)
                logger.info('enum-mig D13 原文件 rename 保留: %s', ascii(_bak))
            if not os.path.exists(DB_PATH):
                # 工作副本缺失（首次迁移或上次中断）才从备份取一致快照（含 WAL 内容）。
                # 硬约束：绝不能用备份覆盖已存在的工作副本——否则两次启动之间录入的数据
                # 会被静默丢弃（卡 167 实测：72 单被回退成 71 单）。
                _src = sqlite3.connect(f'file:{_bak}?mode=ro', uri=True)
                _dst_new = sqlite3.connect(DB_PATH)
                _src.backup(_dst_new)
                _src.close()
                _dst_new.close()
            # 在工作副本上跑迁移（单事务）
            _dst = sqlite3.connect(DB_PATH)
            _dst.row_factory = sqlite3.Row
            _dst.execute('PRAGMA foreign_keys=ON')
            try:
                _migrate_enum_codes(_dst)
                _dst.commit()
                logger.info('enum-mig 迁移成功，user_version=%d', ENUM_CODE_MIGRATION_VERSION)
            except MigrationError:
                _dst.rollback()
                _dst.close()
                raise
            except Exception as _me:
                _dst.rollback()
                _dst.close()
                # F4（Spec 43 D1）：禁止「放回原文件 + 兼容模式继续启动」。
                # 本函数运行在升级工作副本上时（D8），原库从未被改动，直接抛出即可；
                # 现场包与还原指引由 `_upgrade_with_swap` 统一生成。
                logger.error('enum-mig 迁移失败: %s', _me, exc_info=True)
                _logdir = os.path.join(os.path.dirname(DB_PATH), 'logs')
                os.makedirs(_logdir, exist_ok=True)
                import traceback
                with open(os.path.join(_logdir, 'enum-migration-error.log'), 'a', encoding='utf-8') as _lf:
                    _lf.write(f'\n=== {datetime.now().isoformat()} ===\n')
                    traceback.print_exc(file=_lf)
                raise MigrationError(f'枚举编码层迁移失败：{_me}')
            else:
                _dst.close()
        except MigrationError:
            raise
        except Exception as _be:
            logger.error('enum-mig 备份/迁移异常: %s', _be, exc_info=True)
            raise MigrationError(f'枚举编码层备份/迁移异常：{_be}')
    # 枚举层迁移完成留痕（F6 / D4：只记录，不参与判定）
    _record_migration('enum-codes-M0-M18')

    # 迁移：累计消费口径变更（仅统计已归档+已完成+已结算订单），一次性重算全部客户
    try:
        _mig_conn = get_db()
        _cids = [r[0] for r in _mig_conn.execute("SELECT id FROM customers").fetchall()]
        for _cid in _cids:
            _done_vals = _enum_sql_values('stage', {get_done_stage()})
            _paid_vals = _enum_sql_values('payment', get_paid_statuses())
            _row = _mig_conn.execute(
                f"""SELECT COUNT(*) as cnt, COALESCE(SUM(actual_received), 0) as total
                   FROM orders
                   WHERE customer_id = ?
                     AND is_archived = 1
                     AND current_stage IN ({','.join('?' * len(_done_vals))})
                     AND payment_status IN ({','.join('?' * len(_paid_vals))})""",
                [_cid] + _done_vals + _paid_vals
            ).fetchone()
            _mig_conn.execute(
                "UPDATE customers SET total_spent = ?, purchase_count = ?, updated_at = datetime('now','localtime') WHERE id = ?",
                (_row['total'], _row['cnt'], _cid)
            )
        _mig_conn.commit()
        _mig_conn.close()
    except Exception:
        pass
    # P19-F10：迁移可能改写 orders 数据（auto-discover 来源），启动期统一失效 choices 缓存
    _invalidate_choices_cache()
    # Spec12：stage_flows 缓存也随启动失效（_ensure_default_settings 可能已回填默认流程）
    _invalidate_stage_flows_cache()
    # P20-F14：图片引用一致性自愈（用户绕过应用手动删 uploads 文件后，
    # order_images 记录与 orders 封面三列残留 → 画廊失效链接；启动时自动对齐）
    repair_image_consistency()
    # Spec26：清理孤儿收款流水（旧版 exe 删单遗留 / 手动改库防御）
    _cleanup_orphan_payments()
    # Spec37：同批清理孤儿收款约定 + 解绑悬空 plan_id
    _cleanup_orphan_plans()
    # 卡 169 D-3：升级后**首启**即清中文后缀配色键。位置必须在迁移引擎之后：引擎在
    # 本函数后段才把 user_version 置为 33，且生成型 code（src_NNN/cmt_NNN）的标签
    # 映射由 seed_choice_items 写入 choice_items —— 两者都就绪判据才准（实测放在
    # 播种点会被 `_enum_codes_migrated` 拦下，升级后首启漏清、第二次启动才生效）。
    _cc = get_db()
    try:
        if _enum_codes_migrated(_cc):
            _cleanup_legacy_palette_keys(_cc)
            _cc.commit()
    except Exception as e:
        logger.error('卡169 D-3 配色键清理失败（不阻断启动）: %s', e)
    finally:
        _cc.close()


def _cleanup_orphan_payments() -> int:
    """Spec 26：清理无有效订单引用的收款流水（孤儿记录），返回清理条数。

    来源场景：旧版 exe（不知 order_payments 表）删单后遗留、或用户绕过应用
    手动改库。启动例行清理；失败记录日志不阻断启动（spec §7 风险登记册）。
    """
    try:
        with transaction() as conn:
            cur = conn.execute(
                "DELETE FROM order_payments WHERE NOT EXISTS "
                "(SELECT 1 FROM orders o WHERE o.id = order_payments.order_id)"
            )
            removed = cur.rowcount or 0
        if removed:
            logger.info('Spec26 孤儿收款记录清理：%d 条', removed)
        return removed
    except Exception as e:
        logger.error('孤儿收款记录清理失败: %s', e)
        return 0


def _cleanup_orphan_plans() -> int:
    """Spec 37：清理无有效订单引用的收款约定（与孤儿流水同批例行清理）。
    另解绑指向已不存在约定的流水（删计划后残留的悬空 plan_id）。"""
    try:
        with transaction() as conn:
            cur = conn.execute(
                "DELETE FROM order_payment_plans WHERE NOT EXISTS "
                "(SELECT 1 FROM orders o WHERE o.id = order_payment_plans.order_id)"
            )
            removed = cur.rowcount or 0
            cur2 = conn.execute(
                "UPDATE order_payments SET plan_id = NULL WHERE plan_id IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM order_payment_plans p "
                "WHERE p.id = order_payments.plan_id)"
            )
            unbound = cur2.rowcount or 0
        if removed or unbound:
            logger.info('Spec37 孤儿约定清理：%d 条，解绑悬空流水 %d 条', removed, unbound)
        return removed
    except Exception as e:
        logger.error('孤儿收款约定清理失败: %s', e)
        return 0


CHOICE_REGISTRY = {
    'stage': {
        # Spec 56：自定义阶段经编辑器可获得 stg_NNN code（D24）。
        # 系统 7 阶段 code（pending/sketch/…/completed/cancelled）仍由 CODE_TO_LABEL 承载、
        # is_builtin 保护，设置页 choice 管理仍硬编码 source/commission_type，不暴露 stage 增删。
        'editable': True,
        'default': 'pending,sketch,lineart,detail,finish,completed,cancelled',
        'field': 'current_stage',  # orders 表中的字段名
    },
    'ddl': {
        'editable': False,
        'default': 'normal,due,overdue,done,refund',
        'field': 'ddl_status',
    },
    'payment': {
        'editable': False,  # 系统锁定，不可自定义
        'default': 'deposit_paid,unpaid,settled,waived',
        'field': 'payment_status',
    },
    'source': {
        'editable': True,
        'default': '米画师,B站工坊,画加,微信,QQ,其他',
        'field': 'source',
    },
    'commission_type': {
        'editable': True,
        'default': '单人半身,色稿大头,双人横插,立绘,场景插画,Q版,服设,厚涂头像',
        'field': 'commission_type',
    },
}

# 需要特殊处理的"已收款"状态（用于收入统计 SQL）
# Spec33 卡 160：值空间换 code（D7：两常量分置保留原注释——code 空间下仍拆分）
PAID_STATUSES = {'settled'}

# P19-F1 归档判定的收款状态集合：与收入统计拆分——
# 免收单「要归档但不计收入」，故 PAID_STATUSES 保持收入统计专用不动，归档判定用本集合。
ARCHIVE_PAID_STATUSES = {'settled', 'waived'}

# Spec 72 卡 337：详情页「定金/尾款已收/已交」等**展示判定**的唯一来源
# （此前模板两处手写 `['deposit_paid','settled']`——改一处要改多处）。
# 口径严格沿用原判定：整单已结算 / 部分到账（deposit_paid，显示名「部分到账」）。
# 不含免收（waived，人工豁免）——不改语义。
RECEIVED_STATUSES = {'deposit_paid', 'settled'}

# ═══════════════════════════════════════════════════════════
# Spec 33 枚举编码中枢（卡 158 · 纯新增，零行为变化）
#
# 三层结构，职责严格分离，**不得互相顶替**：
#   CODE_TO_LABEL        —— code → 唯一规范显示名（「反查输出」用）
#   LEGACY_LABEL_TO_CODE —— 任意已知写法 → code（「识别输入」用，一 code 可多别名）
#   RESERVED_ENUM_CODES  —— 保留字，分宽/严两套判定（见两个判定函数注释）
#
# ⚠️ 卡 157 预演实发过两个坑，本节设计正是为规避它们：
#   1. 别名反查歧义：`🔴逾期` 与 `逾期` 同指 overdue，若拿字典翻转当反查源，
#      结果取决于哪个键后写入 —— 会把一次正确迁移误判成数据漂移。
#      故 CODE_TO_LABEL 单独定义，一 code 只有一个显示名，且该值一律等于
#      **当前线上实际显示串**（`🔴逾期` 表情符在前 / `已完成✅` 在后，
#      位置不同是历史事实，照抄才能证明 D2「展示层零退化」）。
#   2. 保留字判据宽严不可混用：M0 迁移预审计用严判据（误拦 = 整个升级被阻断），
#      新建侧拒绝用宽判据（误拒 = 用户换个名）。
#
# 本卡不动 CHOICE_REGISTRY 的 `default` 逗号串（值空间换码属卡 160），
# 因此全项目行为与本卡之前完全一致。
# ═══════════════════════════════════════════════════════════

# kind → orders 列名（与 CHOICE_REGISTRY 的键同源）
ENUM_FIELD = {
    'stage': 'current_stage',
    'ddl': 'ddl_status',
    'payment': 'payment_status',
    'source': 'source',
    'commission_type': 'commission_type',
}
COLUMN_TO_ENUM_KIND = {v: k for k, v in ENUM_FIELD.items()}

# code → 规范显示名（唯一反查源；字典顺序即下拉展示顺序）
CODE_TO_LABEL = {
    'stage': {
        'pending': '待开始', 'sketch': '色稿', 'lineart': '线稿',
        'detail': '细化', 'finish': '收尾', 'completed': '完成',
        'cancelled': '退单',
    },
    'ddl': {
        'normal': '正常', 'due': '即将到期', 'overdue': '\U0001f534逾期',
        'done': '已完成✅', 'refund': '已退单',
    },
    'payment': {
        # Spec 72 卡 336：deposit_paid 的判定是「Σ流水 > 0 且 < 应收净额」，
        # 不代表「定金约定到账」——显示文案改为「部分到账」避免与定金约定混淆。
        'deposit_paid': '部分到账', 'unpaid': '未收款', 'settled': '已结算',
        'waived': '免收',
    },
    'source': {
        'mihuashi': '米画师', 'bili': 'B站工坊', 'huajia': '画加',
        'wechat': '微信', 'qq': 'QQ', 'other': '其他',
    },
    'commission_type': {
        'cmt_001': '单人半身', 'cmt_002': '色稿大头', 'cmt_003': '双人横插',
        'cmt_004': '立绘', 'cmt_005': '场景插画', 'cmt_006': 'Q版',
        'cmt_007': '服设', 'cmt_008': '厚涂头像',
    },
}

# 任意已知写法 → code（「识别输入」用；**永久冻结，只增不改不删**，
# 迁移与兼容读都依赖它。一个 code 可有多个别名，但别名绝不能用作反查。）
LEGACY_LABEL_TO_CODE = {
    'stage': {
        '待开始': 'pending', '色稿': 'sketch', '线稿': 'lineart',
        '细化': 'detail', '收尾': 'finish', '完成': 'completed', '退单': 'cancelled',
    },
    'ddl': {
        '正常': 'normal', '即将到期': 'due',
        '\U0001f534逾期': 'overdue', '逾期': 'overdue',
        '已完成✅': 'done', '已完成': 'done',
        '已退单': 'refund',
    },
    'payment': {
        '已收定金': 'deposit_paid', '未收款': 'unpaid', '已结算': 'settled',
        '欠款': 'debt', '免收': 'waived',
        '待收款': 'unpaid',   # 收编 P19-F4 幽灵值（存量 orders 列默认值仍是它）
        '部分到账': 'deposit_paid',  # Spec 72 卡 336：deposit_paid 新显示名（旧名「已收定金」保留识别）
    },
    'source': {
        '米画师': 'mihuashi', 'B站工坊': 'bili', '画加': 'huajia',
        '微信': 'wechat', 'QQ': 'qq', '其他': 'other',
    },
    'commission_type': {
        '单人半身': 'cmt_001', '色稿大头': 'cmt_002', '双人横插': 'cmt_003',
        '立绘': 'cmt_004', '场景插画': 'cmt_005', 'Q版': 'cmt_006',
        '服设': 'cmt_007', '厚涂头像': 'cmt_008',
    },
}

# 系统分配 ID 形态 ^(src|cmt|stg)_\d{3,}$：用户自建值不得长这样
# Spec 56：stage 自定义阶段纳入统一 ID 形态（stg_NNN）
_ID_CODE_RE = re.compile(r'^(src|cmt|stg)_\d{3,}$')

# **宽**判据保留字：全 kind code ∪ 全部已知旧标签。仅供新建侧拒绝使用。
RESERVED_ENUM_CODES = frozenset(
    [c for m in CODE_TO_LABEL.values() for c in m]
    + [lab for m in LEGACY_LABEL_TO_CODE.values() for lab in m]
)


def column_codes(kind: str) -> frozenset:
    """本列合法 code 集合（严判据用）。未知 kind → 空集。"""
    return frozenset(CODE_TO_LABEL.get(kind, {}))


def is_reserved_token(value) -> bool:
    """**宽**判定：值是否占用系统保留字（全 kind code ∪ 旧标签 ∪ ID 形态）。

    用于新建侧拒绝自定义阶段名 / 来源名 / 类别名（spec D17 第 2 层、D18）。
    """
    if not isinstance(value, str) or not value:
        return False
    return value in RESERVED_ENUM_CODES or bool(_ID_CODE_RE.match(value))


def is_ambiguous_in_column(kind: str, value) -> bool:
    """**严**判定：值与本列某个系统 code 同名，但并非本列可转换的旧标签。

    此时转码后无法区分它是用户自定义值还是系统枚举值 —— 例如客户把阶段命名成
    `completed`，会被 is_terminal_stage 判真，进而**静默自动归档并计入收入**。
    迁移预审计 M0 只用本函数；宽判据会把所有未迁移老库都拦死（卡 157 实发）。
    """
    if not isinstance(value, str) or not value:
        return False
    if value not in CODE_TO_LABEL.get(kind, {}):
        return False
    return value not in LEGACY_LABEL_TO_CODE.get(kind, {})


def enum_items(kind: str) -> list:
    """系统枚举项清单 [{'code','label'}, ...]，顺序即展示顺序。"""
    return [{'code': c, 'label': l} for c, l in CODE_TO_LABEL.get(kind, {}).items()]


def enum_label(kind: str, value, with_emoji: bool = True) -> str:
    """code → 显示名。**未知值原样返回**（直通自定义阶段名 / 历史脏值 / 空值）。

    直通是关键兼容性质：迁移前后、自定义值、恢复的老备份，调用方永远拿得到
    可显示字符串，既不会看到裸 code 也不会抛错。
    with_emoji=False 仅对 ddl 有意义（剥掉史实位置的表情符）。
    """
    if value is None:
        return ''
    table = CODE_TO_LABEL.get(kind, {})
    label = table.get(value)
    if label is None:
        code = LEGACY_LABEL_TO_CODE.get(kind, {}).get(value)
        label = table[code] if code else str(value)
    if not with_emoji and kind == 'ddl':
        label = re.sub(r'[^\w一-鿿]', '', label)
    return label


def enum_code(kind: str, value):
    """任意已知写法 → code；认不出来返回 None（自定义值无 code）。"""
    if not isinstance(value, str) or not value:
        return None
    codes = CODE_TO_LABEL.get(kind, {})
    if value in codes:                 # 已是 code
        return value
    return LEGACY_LABEL_TO_CODE.get(kind, {}).get(value)


def enum_code_or_raw(kind: str, value):
    """兼容读：能识别成 code 就换，否则**原样返回**。

    ⚠️ 判「是不是 code」靠查表，绝不靠 `[a-z0-9_]` 字符集猜 —— 实测库里有
    自定义阶段名 `111`、来源 `QQ`、类别字符串 `None`，全是合法 ASCII 形态。
    """
    code = enum_code(kind, value)
    return code if code is not None else value


def _enum_sql_values(kind: str, codes) -> list:
    """SQL IN 子句兼容值：code ∪ 映射到这些 code 的旧中文标签。
    使 recalc_customer_stats 等裸 SQL 在未迁移/已迁移库上同样工作。"""
    vals = set(codes)
    for lab, code in LEGACY_LABEL_TO_CODE.get(kind, {}).items():
        if code in vals:
            vals.add(lab)
    return list(vals)


def is_overdue_ddl(value) -> bool:
    """转发壳：实现见 services.archive.is_overdue_ddl（Spec 46 / A03-3）。"""
    return _archive.is_overdue_ddl(value)


def is_done_stage(value) -> bool:
    """是否完成类终态（兼容 `完成` 与 `completed`）。"""
    return enum_code_or_raw('stage', value) == 'completed'


def is_cancelled_stage(value) -> bool:
    """是否退单类终态（兼容 `退单` 与 `cancelled`）。"""
    return enum_code_or_raw('stage', value) == 'cancelled'


def column_enum_label(column: str, value, with_emoji: bool = True) -> str:
    """按 orders 列名取显示名（模板过滤器 `|stage_label` 的统一后端）。"""
    return enum_label(COLUMN_TO_ENUM_KIND.get(column, column), value, with_emoji)


# ═══════════════════════════════════════════════════════════
# Spec 33 来源/稿件类别稳定 ID 数据层（卡 159）
#
# 动机（spec D8）：痛点是「改一次名要搬 default_fee_ / cal_source_ / platform_fee_
# 三类中文配置键」。只有把每来源的附属属性（is_platform / default_fee_pct）
# 变成**列**才根治 —— settings-JSON 路线只是把中文键换成中文值，改名照样要搬运。
#
# ⚠️ 本卡「零行为变化」的边界：四个读函数改走表，但**入参与返回一律仍是 label
#    （中文显示名）**，值空间换码发生在卡 160/164。故本卡可独立 revert。
#
# ⚠️ sort_order 语义：一律按**用户列表原序**排（顺序是用户资产，spec M13）。
#    内置项只参与「先占码」以保证动态 ID 不抢占内置号段（卡 157 实发缺陷），
#    **不参与定序**。若把内置项排到最前，升级后下拉顺序会被重排 = 行为变化。
# ═══════════════════════════════════════════════════════════

_CHOICE_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS choice_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL,
    code            TEXT NOT NULL,
    label           TEXT NOT NULL,
    is_platform     INTEGER NOT NULL DEFAULT 0,
    default_fee_pct REAL    NOT NULL DEFAULT 5.0,
    sort_order      INTEGER NOT NULL DEFAULT 0,
    is_builtin      INTEGER NOT NULL DEFAULT 0,
    fee_base        TEXT NOT NULL DEFAULT 'gross',
    fee_rounding    TEXT NOT NULL DEFAULT 'cent2',
    fee_preset      TEXT NOT NULL DEFAULT '',
    fee_tier_json   TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (kind, code)
)"""

_CHOICE_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_choice_items_kind
    ON choice_items(kind, sort_order, id)"""

# 刻意**不加** UNIQUE(kind, label)：改名「A↔B 对调」会在中间态撞唯一索引而死锁；
# 标签唯一性放到服务层（add/rename 各自查重并返回用户可读错误）。

# 卡 168：迁移前本键存的是中文标签序，是「用户排好的顺序」的唯一来源，
# M13 删键后顺序只认 choice_items.sort_order（seed 不再覆写）。
_CHOICE_LIST_KEY = {'source': 'source_list', 'commission_type': 'commission_type_list'}
# Spec 56：stage 自定义阶段经编辑器获得 stg_NNN code（系统 7 阶段 code 仍由 CODE_TO_LABEL 承载）
_CHOICE_ID_PREFIX = {'source': 'src', 'commission_type': 'cmt', 'stage': 'stg'}

# 卡 168：platform_sources 键随 T168.4 一并删除，全新库的平台标记靠本常量播种
# （取自卡 168 之前 `_ensure_default_settings` 里该键的老默认值
# `米画师,B站工坊,画加` —— 少了 mihuashi 会让全新库的平台单手续费静默归零）；
# 既有库靠 choice_items.is_platform 列自身承载。
BUILTIN_PLATFORM_CODES = frozenset({'mihuashi', 'bili', 'huajia'})

# ── Spec 57（R10 平台手续费规则引擎）：计费基数与取整规则 ──────────────
# 术语：计费基数 = 用哪个金额乘费率。gross = 应报总额（买家付的总额，现状口径）；
# net = 到手额（扣除手续费后画师实收）。米画师实测按「到手额」计费。
# 取整规则 = 计算结果的取舍方式。cent2 = 保留两位小数（现状）；
# floor_yuan = 向下取整到整元；round_yuan = 四舍五入到整元。
FEE_BASE_GROSS = 'gross'
FEE_BASE_NET = 'net'
FEE_ROUNDING_CENT2 = 'cent2'
FEE_ROUNDING_FLOOR_YUAN = 'floor_yuan'
FEE_ROUNDING_ROUND_YUAN = 'round_yuan'

VALID_FEE_BASES = (FEE_BASE_GROSS, FEE_BASE_NET)
VALID_FEE_ROUNDINGS = (FEE_ROUNDING_CENT2, FEE_ROUNDING_FLOOR_YUAN,
                       FEE_ROUNDING_ROUND_YUAN)

# 内置平台规则播种表：code → (fee_base, fee_rounding)
# 米画师为首个落地对象，规则由 227 条真实账单反推（见《米画师手续费规则推算》）：
#   服务费 = 向下取整（到手额 × 5%）。
# 其余平台（B站工坊 / 画加）**不登记** —— 沿用缺省 gross + cent2（现状行为），
# 待取得官方费率资料后另行配置。
BUILTIN_FEE_RULES: dict[str, tuple[str, str]] = {
    'mihuashi': (FEE_BASE_NET, FEE_ROUNDING_FLOOR_YUAN),
}

# Spec 82：手续费规则「预设模板」——设置页规则下拉的预设选项（单一真源）。
# 三个预设：
#   mihuashi_window  米画师·橱窗 → 总额·取整到元（gross|floor_yuan）
#   mihuashi_project 米画师·企划 → 到手额·取整到元（net|floor_yuan）
#   huajia_tier      画加·2026年8月新规 → 阶梯（≤500 元 5%，超出 500 部分 1%）
# 预设只是「预设名 + 字段值」的组合：选中预设时把字段写入 choice_items，计算仍读字段。
FEE_PRESET_MIHUASHI_WINDOW = 'mihuashi_window'
FEE_PRESET_MIHUASHI_PROJECT = 'mihuashi_project'
FEE_PRESET_HUAJIA_TIER = 'huajia_tier'
FEE_PRESETS: dict[str, dict] = {
    FEE_PRESET_MIHUASHI_WINDOW: {
        'label': '米画师·橱窗', 'fee_base': FEE_BASE_GROSS,
        'fee_rounding': FEE_ROUNDING_FLOOR_YUAN, 'tier': '',
    },
    FEE_PRESET_MIHUASHI_PROJECT: {
        'label': '米画师·企划', 'fee_base': FEE_BASE_NET,
        'fee_rounding': FEE_ROUNDING_FLOOR_YUAN, 'tier': '',
    },
    FEE_PRESET_HUAJIA_TIER: {
        'label': '画加·2026年8月新规（阶梯）', 'fee_base': 'tier',
        'fee_rounding': FEE_ROUNDING_CENT2,
        'tier': '{"threshold":500,"pct1":5,"pct2":1}',
    },
}
FEE_BASE_TIER = 'tier'
VALID_FEE_BASES = VALID_FEE_BASES + (FEE_BASE_TIER,)

# 幂等加列：既有库在 DDL 建表时缺这两列（CREATE TABLE IF NOT EXISTS 不补列）
_CHOICE_FEE_RULE_COLUMNS = (
    ('fee_base', "TEXT NOT NULL DEFAULT 'gross'"),
    ('fee_rounding', "TEXT NOT NULL DEFAULT 'cent2'"),
    # Spec 82：预设名 + 阶梯参数（旧库靠 ALTER 获得）
    ('fee_preset', "TEXT NOT NULL DEFAULT ''"),
    ('fee_tier_json', "TEXT NOT NULL DEFAULT ''"),
)


def _ensure_choice_fee_rule_columns(conn) -> int:
    """为既有库补 Spec 57 两列（幂等：列已存在则跳过）。返回实际新增列数。

    D13（只加不改）：仅 ADD COLUMN，不改写任何既有数据；缺省值取现状语义，
    故加列后存量行的计算行为与加列前**逐位一致**。
    """
    have = {r[1] for r in conn.execute('PRAGMA table_info(choice_items)')}
    added = 0
    for col, ddl in _CHOICE_FEE_RULE_COLUMNS:
        if col in have:
            continue
        conn.execute(f'ALTER TABLE choice_items ADD COLUMN {col} {ddl}')
        added += 1
    if added:
        logger.info('Spec 57：choice_items 补列 %d 个（fee_base / fee_rounding）', added)
    return added


def apply_builtin_fee_rules(conn) -> int:
    """把内置平台规则写入 choice_items（仅在该行**仍为缺省规则**时写）。返回写入行数。

    「仍为缺省才写」是幂等与用户主权的共同基石：
      - 首次安装 / 升级：行为 gross+cent2 → 写为内置规则；
      - 用户后续在设置页改过规则：值非缺省 → 不再覆写，尊重用户选择。
    与 `apply_legacy_source_settings` 的「键存在才应用」同构。
    """
    # 列可能尚未补（老库建表后未经 _ensure_choice_fee_rule_columns）
    try:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(choice_items)')}
    except Exception:
        return 0
    if 'fee_base' not in cols or 'fee_rounding' not in cols:
        return 0
    applied = 0
    for code, (fbase, fround) in BUILTIN_FEE_RULES.items():
        cur = conn.execute(
            "UPDATE choice_items SET fee_base=?, fee_rounding=? "
            "WHERE kind='source' AND code=? AND fee_base=? AND fee_rounding=?",
            (fbase, fround, code, FEE_BASE_GROSS, FEE_ROUNDING_CENT2)).rowcount
        applied += cur or 0
    # Spec 82：画加默认走「画加·2026年8月新规」阶梯预设（仅当该行仍为缺省 gross+cent2 时写）
    _hj = FEE_PRESETS[FEE_PRESET_HUAJIA_TIER]
    cur = conn.execute(
        "UPDATE choice_items SET fee_base=?, fee_rounding=?, fee_preset=?, fee_tier_json=? "
        "WHERE kind='source' AND code='huajia' AND fee_base=? AND fee_rounding=? "
        "AND COALESCE(fee_preset, '') = ''",
        (_hj['fee_base'], _hj['fee_rounding'], FEE_PRESET_HUAJIA_TIER, _hj['tier'],
         FEE_BASE_GROSS, FEE_ROUNDING_CENT2)).rowcount
    applied += cur or 0
    if applied:
        logger.info('Spec 57/82：内置平台费率规则播种 %d 项', applied)
    return applied


def get_fee_preset_for_source(source) -> str:
    """Spec 82：取来源当前命中的预设名（'' 表示未用预设）。"""
    if not source:
        return ''
    code = resolve_choice_code('source', source) or source
    for r in get_choice_rows('source'):
        if r.get('code') != code:
            continue
        return (r.get('fee_preset') or '') if r.get('fee_preset') in FEE_PRESETS else ''
    return ''


def get_fee_tier_for_source(source):
    """Spec 82：取来源的阶梯参数（fee_base=='tier' 时返回 dict，否则 None）。

    退化优先：JSON 解析失败 / 字段缺失一律返回 None（计算回落到普通 gross/cent2 口径）。
    """
    if not source:
        return None
    code = resolve_choice_code('source', source) or source
    for r in get_choice_rows('source'):
        if r.get('code') != code:
            continue
        if (r.get('fee_base') or '') != FEE_BASE_TIER:
            return None
        raw = r.get('fee_tier_json') or ''
        if not raw:
            return None
        try:
            import json as _json
            d = _json.loads(raw)
            return d if isinstance(d, dict) and 'threshold' in d else None
        except Exception:
            return None
    return None


def get_fee_rule_for_source(source) -> tuple[str, str]:
    """Spec 57：取来源的手续费规则 `(fee_base, fee_rounding)`；取不到 → 缺省 gross + cent2。

    入参兼容 code 与中文标签（与 `get_default_fee_for_source` 同构，卡 169 D-2 教训）。
    读不到行（表未播种 / 来源未登记）时**一律返回缺省**，保证退化到现状行为。
    """
    if not source:
        return (FEE_BASE_GROSS, FEE_ROUNDING_CENT2)
    code = resolve_choice_code('source', source) or source
    for r in get_choice_rows('source'):
        if r.get('code') != code:
            continue
        fbase = r.get('fee_base') or FEE_BASE_GROSS
        fround = r.get('fee_rounding') or FEE_ROUNDING_CENT2
        if fbase not in VALID_FEE_BASES:
            fbase = FEE_BASE_GROSS
        if fround not in VALID_FEE_ROUNDINGS:
            fround = FEE_ROUNDING_CENT2
        return (fbase, fround)
    return (FEE_BASE_GROSS, FEE_ROUNDING_CENT2)


def ensure_choice_items_table(conn=None) -> None:
    """建表 + 建索引（幂等）。conn 传入时在既有事务内执行，不自开连接。

    Spec 57：建表后再补 fee_base / fee_rounding 两列（既有库靠 ALTER 获得）。
    """
    own = conn is None
    if own:
        conn = get_db()
    conn.execute(_CHOICE_TABLE_DDL)
    conn.execute(_CHOICE_INDEX_DDL)
    _ensure_choice_fee_rule_columns(conn)
    if own:
        conn.commit()
        conn.close()


def _next_choice_code(conn, kind: str) -> str:
    """分配 `src_%03d`/`cmt_%03d`：跳过内置号段，且跳过已存在行。

    ⚠️ 卡 157 预演实发的致命缺陷：原实现只取 MAX+1，当用户自建项先于内置项落库时
    会把内置号段抢走（实测 `半身` 拿走 `cmt_005` = 场景插画的位置），随后内置项
    `INSERT OR IGNORE` 静默跳过 → 两个类别共用一个 code，
    cal_commission_* 颜色键互相覆盖。**客户会在升级后发现类别颜色莫名改变。**
    """
    taken = set(CODE_TO_LABEL.get(kind, {}))
    row = conn.execute(
        'SELECT MAX(CAST(substr(code, 5) AS INTEGER)) FROM choice_items WHERE kind=?',
        (kind,)).fetchone()
    n = (row[0] or 0) + 1
    prefix = _CHOICE_ID_PREFIX[kind]
    while True:
        cand = f'{prefix}_{n:03d}'
        if cand in taken or conn.execute(
                'SELECT 1 FROM choice_items WHERE kind=? AND code=?',
                (kind, cand)).fetchone():
            n += 1
            continue
        return cand


def _upsert_choice_item(conn, kind: str, code: str, label: str,
                        sort_order: int, is_builtin: int,
                        is_platform: int = 0) -> None:
    """仅在 (kind,code) 不存在时按传入值插入；已存在则什么都不改。

    卡 168：旧实现用 ON CONFLICT 覆写 label/sort_order/is_builtin，等于每次建表
    都把用户排好的顺序、改过的名称、勾好的平台标记倒推回注册表默认值（实测
    来源顺序被重排、平台标记反复回滚）。用户侧属性一律归用户，启动只做补行。
    同名 label 冲突（同 code 已属别的 label）仍炸出 —— 改名走 `rename_choice_item`。
    """
    row = conn.execute('SELECT label FROM choice_items WHERE kind=? AND code=?',
                       (kind, code)).fetchone()
    if row is not None:
        if row[0] != label:
            # 不再静默覆盖 —— 颜色键与费率会随 code 归属走，覆盖即数据丢失
            raise RuntimeError(
                f'choice_items 冲突：{kind} 的 {code} 已属 {row[0]!r}，拒绝改判给 {label!r}')
        return
    conn.execute(
        'INSERT INTO choice_items (kind, code, label, sort_order, is_builtin, is_platform) '
        'VALUES (?,?,?,?,?,?)',
        (kind, code, label, sort_order, is_builtin, 1 if is_platform else 0))


def _insert_choice_item_if_missing(conn, kind: str, code: str, label: str,
                                  sort_order: int, is_builtin: int,
                                  is_platform: int = 0) -> bool:
    """仅在 (kind,code) 不存在时插入；既有行的 label / sort_order / 标记一律不动。

    卡 168：seed 专用。既有行代表用户确认过的顺序与显示名（可能已改名），
    每次启动都不该被注册表默认值覆写，也不能因改名而抛冲突异常。
    与 `_upsert_choice_item` 的差别正是「不改名也不炸」。
    """
    row = conn.execute('SELECT 1 FROM choice_items WHERE kind=? AND code=?',
                       (kind, code)).fetchone()
    if row is not None:
        return False
    conn.execute(
        'INSERT INTO choice_items (kind, code, label, sort_order, is_builtin, is_platform) '
        'VALUES (?,?,?,?,?,?)',
        (kind, code, label, sort_order, is_builtin, 1 if is_platform else 0))
    return True


def apply_legacy_source_settings(conn) -> int:
    """把 settings 里**仍残存**的 `platform_sources` / `default_fee_<label>` 落到
    choice_items 的 is_platform / default_fee_pct 列。返回应用的键数。

    ⚠️ 「键存在才应用」是本函数的幂等基石，也是它能同时服务卡 159 与卡 165 的原因：
      - 卡 159-164 阶段：settings 键还在 → 每次 seed 都按 settings 覆盖列（结果恒定）
      - 卡 165 之后：M11/M12 已删这些键 → 本函数无操作，**不会把用户后来在设置页
        改过的列值倒退回历史 settings 值**

    卡 159 实测教训：漏掉这一步会让 is_platform 全为 0，`get_platform_sources()`
    返回空集 → 所有平台单手续费静默归零。

    ⚠️ 只搬 is_platform 门内的东西不等于放过非平台来源的 default_fee_ 惰性值 ——
    实测库里 `default_fee_微信` 之类确实存在，全靠 `get_default_fee_for_source`
    的先查平台门才没生效。这里照搬进列（值保留），门仍在读函数上，语义一字不变。
    """
    applied = 0
    prow = conn.execute("SELECT value FROM settings WHERE key='platform_sources'").fetchone()
    if prow:
        plats = {x.strip() for x in (prow[0] or '').split(',') if x.strip()}
        for row in conn.execute('SELECT code, label FROM choice_items '
                                "WHERE kind='source'").fetchall():
            want = 1 if row['label'] in plats else 0
            cur = conn.execute('SELECT is_platform FROM choice_items WHERE code=?',
                               (row['code'],)).fetchone()
            if cur and cur[0] != want:
                conn.execute('UPDATE choice_items SET is_platform=? WHERE code=?',
                             (want, row['code']))
                applied += 1
        # settings 里有平台名但表内无对应行（新导入的自定义来源）→ 兜底补标
        for lbl in plats:
            fixed = LEGACY_LABEL_TO_CODE['source'].get(lbl)
            if fixed:
                conn.execute('UPDATE choice_items SET is_platform=1 '
                             "WHERE kind='source' AND code=?", (fixed,))
    for srow in conn.execute("SELECT key, value FROM settings "
                             "WHERE key LIKE 'default_fee_%'").fetchall():
        lbl = srow[0][len('default_fee_'):]
        try:
            fee = float(srow[1] or 5)
        except (TypeError, ValueError):
            continue
        crow = conn.execute('SELECT code, default_fee_pct FROM choice_items '
                            "WHERE kind='source' AND label=?", (lbl,)).fetchone()
        if crow and float(crow['default_fee_pct']) != fee:
            conn.execute('UPDATE choice_items SET default_fee_pct=? WHERE code=?',
                         (fee, crow['code']))
            applied += 1
    if applied:
        logger.info('choice_items 应用 settings 残存平台/费率 %d 项', applied)
    return applied


def dedup_choice_items(conn) -> int:
    """同 (kind,label) 多行时保留最小 id 那行，删除其余，并迁移已引用它的数据。

    本卡首次实现的缺陷会在开发库留下重复行，这里做一次自愈清理；
    因 orders.* 此刻仍是中文 label 空间（值空间换码在卡 160/164），
    删多余 code 不影响任何订单数据。
    """
    removed = 0
    for kind in ('source', 'commission_type'):
        groups = conn.execute(
            'SELECT label, COUNT(*) n, MIN(id) keep_id FROM choice_items '
            'WHERE kind=? GROUP BY label HAVING n > 1', (kind,)).fetchall()
        for g in groups:
            dupes = conn.execute(
                'SELECT code FROM choice_items WHERE kind=? AND label=? AND id!=?',
                (kind, g['label'], g['keep_id'])).fetchall()
            for d in dupes:
                prefix = {'source': 'cal_source_',
                          'commission_type': 'cal_commission_'}[kind]
                conn.execute('DELETE FROM settings WHERE key=?', (prefix + d[0],))
                cur = conn.execute('DELETE FROM choice_items WHERE kind=? AND code=?',
                                   (kind, d[0]))
                removed += cur.rowcount
    if removed:
        logger.info('choice_items 去重：删除 %d 个重复行', removed)
    return removed


def purge_code_named_items(conn) -> int:
    """清理「label 恰等于本 kind 另一行 code」的伪行，返回删除数。

    卡 165 迁移后 seed 把 orders 列里的英文码当 label 重新登记，每启动一次多一批
    （实测 source `src_002..src_007` / commission `cmt_017..cmt_024` 共 14 行，
    第二代还出现 `src_007` 的 label = `'src_001'` 这种链式污染）。

    ⚠️ 判据故意收窄到「label 命中已有 code」+「orders 无引用」两条同时成立：
    真实数据里确实存在名叫 `QQ`（11 单）/`None`（2 单）的类别与名叫 `行书` 的来源，
    它们只是「名字长得像代码或怪」，不是伪行 —— 逐值核对 `orders.pre-v1.5.0.db` 确认。
    """
    removed = 0
    for kind, column in (('source', 'source'), ('commission_type', 'commission_type')):
        # 先一次性取全，避免边删边判导致链式伪行（label 指向另一伪行 code）漏网
        rows = conn.execute(
            'SELECT c1.code FROM choice_items c1 WHERE c1.kind=? AND c1.code != c1.label '
            'AND EXISTS (SELECT 1 FROM choice_items c2 WHERE c2.kind=c1.kind '
            'AND c2.code=c1.label)', (kind,)).fetchall()
        prefix = 'cal_source_' if kind == 'source' else 'cal_commission_'
        for r in rows:
            code = r[0]
            ref = conn.execute(
                f'SELECT COUNT(*) FROM orders WHERE {column}=?', (code,)).fetchone()[0]
            if ref:
                logger.warning('伪行 %s/%s 被 %d 个订单引用，保留（防数据丢失）',
                               kind, code, ref)
                continue
            conn.execute('DELETE FROM settings WHERE key=?', (prefix + code,))
            conn.execute('DELETE FROM choice_items WHERE kind=? AND code=?', (kind, code))
            removed += 1
    if removed:
        logger.info('choice_items 清理伪行 %d 个（label 命中本 kind 已知 code）', removed)
    return removed


def seed_choice_items(conn) -> dict:
    """幂等播种两类可编辑枚举，返回 {kind: {label: code}}。

    卡 168 起只做两件事：**补缺失的行** + **补登记 orders 里仍未被认识的用户值**。
    既有行的 label / sort_order / is_platform 一律不碰（旧实现每次启动都按注册表
    默认值覆写，实测把用户排好的来源顺序重排、平台标记回滚，且把 orders 里的英文码
    当成新用户值反复登记，每启动一次多一批假选项）。

    本函数即卡 165 的 M13 复用体，迁移与常态播种共用一份实现（禁止两处各写）：
    迁移期 `settings[source_list]` 还带着用户原序，用它定序；迁移后键已删，
    顺序只认 `choice_items.sort_order`。
    """
    ensure_choice_items_table(conn)
    dedup_choice_items(conn)          # 先自愈历史重复行，再按 label 复用码
    purge_code_named_items(conn)      # 再清「码当名」的伪行（卡 168）
    out = {}
    for kind, column in (('source', 'source'), ('commission_type', 'commission_type')):
        builtin = list(CODE_TO_LABEL.get(kind, {}))          # 注册表内置序
        builtin_labels = [CODE_TO_LABEL[kind][c] for c in builtin]
        fixed = {label: code for code, label in CODE_TO_LABEL[kind].items()}

        # 迁移期用户原序（键已被 M13 删除后为空）
        srow = conn.execute('SELECT value FROM settings WHERE key=?',
                            (_CHOICE_LIST_KEY[kind],)).fetchone()
        listed = [x.strip() for x in (srow[0] or '').split(',') if x.strip()] if srow else []
        try:
            drows = conn.execute(
                f'SELECT DISTINCT {column} FROM orders '
                f"WHERE {column} IS NOT NULL AND {column} != ''").fetchall()
            db_vals = [r[0] for r in drows]
        except Exception:
            db_vals = []

        # 存量行：用户已确认的顺序与显示名，本函数绝不改写
        existing = {r['label']: r['code'] for r in conn.execute(
            'SELECT code, label FROM choice_items WHERE kind=?', (kind,)).fetchall()}
        existing_codes = set(existing.values())
        first_run = not existing              # 首次安装 / 迁移中：表还是空的
        next_sort = (conn.execute('SELECT COALESCE(MAX(sort_order), -1) FROM choice_items '
                                  'WHERE kind=?', (kind,)).fetchone()[0] or -1) + 1

        seq, seen = [], set()

        def _add(lbl):
            if lbl and lbl not in seen:
                seen.add(lbl)
                seq.append(lbl)

        for lbl in listed:                            # ① 迁移期用户原序优先
            _add(lbl)
        if first_run:
            # ② 只在空表时补内置项 —— 否则用户从设置页删掉的来源/类别会被启动复活
            for lbl in builtin_labels:
                _add(lbl)
        for v in db_vals:                             # ③ 库内值：认得的跳过，认不得的登记
            if not v or v in existing_codes or enum_code(kind, v) is not None:
                continue
            _add(v)

        mapping = {}
        for lbl in seq:
            code = fixed.get(lbl) or existing.get(lbl)
            if code is None:
                code = _next_choice_code(conn, kind)
            # 内置项也必须落行（全新库靠这里播种）；既有行不改 label/sort_order/标记
            is_plat = 1 if (kind == 'source' and lbl in
                            {CODE_TO_LABEL['source'].get(c, c)
                             for c in BUILTIN_PLATFORM_CODES}) else 0
            if _insert_choice_item_if_missing(conn, kind, code, lbl, next_sort,
                                              1 if lbl in fixed else 0, is_plat):
                next_sort += 1
            mapping[lbl] = code
        out[kind] = mapping
        logger.info('choice_items seed %s：%d 项（内置 %d）',
                    kind, len(seq), len(fixed))
    # 平台标记与费率必须紧随播种应用，否则 is_platform 全 0 → 手续费静默归零
    apply_legacy_source_settings(conn)
    # Spec 57：内置平台费率规则（米画师 = 到手额基数 + 向下取整到元）必须在
    # 补行之后应用，否则新行带着缺省 gross+cent2，米画师规则不生效。
    apply_builtin_fee_rules(conn)
    return out


def get_choice_rows(kind: str) -> list:
    """按 sort_order 读全部行 [{'code','label','is_platform','default_fee_pct',...}]。"""
    conn = get_db()
    try:
        # Spec 57：优先取含费率规则列的完整行；老库尚未补列时降级为不含两列的查询
        # （宁可少两个键让规则走缺省，也不能因列缺失让整个来源系统读空）。
        try:
            rows = conn.execute(
                'SELECT code, label, is_platform, default_fee_pct, sort_order, is_builtin, '
                'fee_base, fee_rounding, fee_preset, fee_tier_json '
                'FROM choice_items WHERE kind=? ORDER BY sort_order, id', (kind,)).fetchall()
        except Exception:
            try:
                rows = conn.execute(
                    'SELECT code, label, is_platform, default_fee_pct, sort_order, is_builtin, '
                    'fee_base, fee_rounding '
                    'FROM choice_items WHERE kind=? ORDER BY sort_order, id', (kind,)).fetchall()
            except Exception:
                rows = conn.execute(
                    'SELECT code, label, is_platform, default_fee_pct, sort_order, is_builtin '
                    'FROM choice_items WHERE kind=? ORDER BY sort_order, id', (kind,)).fetchall()
    except Exception as e:                       # 表尚未建（老库首次导入期）
        logger.error('get_choice_rows(%s) 失败：%s', kind, e)
        rows = []
    finally:
        conn.close()
    return [dict(r) for r in rows]


def get_user_choice_items(kind: str) -> list:
    """用户可编辑枚举（source/commission_type）的界面契约：[{'code','label',...}]。

    表为空时回退注册表内置序。界面一律消费本函数的 code+label 双值，
    不再拿裸字符串自己猜是码还是中文。
    """
    rows = get_choice_rows(kind)
    if rows:
        return rows
    return [{'code': c, 'label': l, 'is_platform': 0, 'default_fee_pct': 5.0,
             'sort_order': i, 'is_builtin': 1,
             'fee_base': BUILTIN_FEE_RULES.get(c, (FEE_BASE_GROSS,))[0],
             'fee_rounding': BUILTIN_FEE_RULES.get(c, (FEE_BASE_GROSS,
                                                       FEE_ROUNDING_CENT2))[1],
             'fee_preset': '', 'fee_tier_json': ''}
            for i, (c, l) in enumerate(CODE_TO_LABEL.get(kind, {}).items())]


def get_stage_label_map() -> dict:
    """阶段 code → 显示名（系统 code ∪ 用户自定义 stg_/历史 code）。

    卡 268 F5：`CODE_TO_LABEL['stage']` 只含系统 7 阶段，自定义阶段（保存时分配
    `stg_NNN`）的中文名只存在于 `choice_items`。前端 `ENUM_LABELS.stage` 与流程
    编辑器 `STAGE_LABEL_MAP` 都读这张表，因此缺了它就会把 `stg_008` 原样显示——
    这正是用户实测「输入色彩、保存后变成 stg_008」的根因。此处一次性聚合，
    供模板注入与下拉选项共用（单一真源）。
    """
    out = dict(CODE_TO_LABEL.get('stage', {}))
    try:
        for r in get_choice_rows('stage'):
            code, label = r['code'], r['label']
            if code and label and code not in out:
                out[code] = label
    except Exception as e:
        logging.error('阶段显示名聚合失败（回退系统枚举）：%s', e)
    return out


def choice_label(kind: str, code) -> str:
    """code → 显示名；查不到（老库未迁移值 / 空）原样返回。"""
    if not code:
        return ''
    for r in get_choice_rows(kind):
        if r['code'] == code:
            return r['label']
    return str(code)


def resolve_choice_code(kind: str, token):
    """入参归一：**code 优先，其次 label**；都认不出返回 None。

    让 URL 书签、旧前端缓存、手工 curl 提交的老中文值都能落到新值空间。
    """
    if not isinstance(token, str) or not token:
        return None
    rows = get_choice_rows(kind)
    for r in rows:
        if r['code'] == token:
            return token
    for r in rows:
        if r['label'] == token:
            return r['code']
    return None


def _ensure_choice_code_conn(conn, kind: str, token):
    """`ensure_choice_code` 的事务内版本：在**调用方连接**上查/建行，不自开事务。

    返回已登记的 code；无法登记（空/非串/保留字）时返回 None。
    """
    if not isinstance(token, str) or not token:
        return None
    code = enum_code(kind, token)
    if code is not None:
        return code
    hit = resolve_choice_code(kind, token)
    if hit is not None:
        return hit
    if is_reserved_token(token):
        return None
    ensure_choice_items_table(conn)
    row = conn.execute('SELECT code FROM choice_items WHERE kind=? AND label=? '
                       'ORDER BY id LIMIT 1', (kind, token)).fetchone()
    if row is not None:
        return row[0]
    code = _next_choice_code(conn, kind)
    srow = conn.execute('SELECT COALESCE(MAX(sort_order), -1) FROM choice_items '
                        'WHERE kind=?', (kind,)).fetchone()
    try:
        _upsert_choice_item(conn, kind, code, token, (srow[0] or 0) + 1, 0)
    except RuntimeError as e:
        # 卡 268 F5：同名 label 已归属别的 code（改名/并发创建）→ 原本 500。
        # 转为可读校验错误，由调用方回滚事务并回显 save_err。
        raise ValueError(f'阶段名「{token}」已被另一条同名记录占用，请换一个名称（{e}）')
    return code


def ensure_choice_code(kind: str, token) -> str:
    """写入侧用户枚举归一：**认得就返回 code，认不出就登记新行再返回 code**。

    卡 164 只做了被动一半（`enum_code_or_raw` 不认就原样透传），于是用户新填的
    来源/类别以中文原样落进 orders 列，界面按 code 反查不到中文。本函数补上登记
    那一半 —— 使 orders 的用户枚举列**永远只有 code**。

    预留字 / 空值 / 非字符串按卡 164 口径原样返回，交给上层校验拒绝或忽略。
    """
    if not isinstance(token, str) or not token:
        return token
    code = enum_code(kind, token)
    if code is None:
        code = resolve_choice_code(kind, token)
    if code is not None:
        return code
    if is_reserved_token(token):
        return token
    with transaction() as conn:
        code = _ensure_choice_code_conn(conn, kind, token)
    _invalidate_choices_cache()
    return code or token


def add_choice_item(kind: str, label: str) -> dict:
    """新建可编辑项。label 去空白后非空且不与现有 label/code 冲突，否则 ValueError。"""
    label = (label or '').strip()
    if not label:
        raise ValueError('名称不能为空')
    if is_reserved_token(label):
        raise ValueError(f'「{label}」是系统保留名称，请换一个')
    with transaction() as conn:
        ensure_choice_items_table(conn)
        row = conn.execute('SELECT 1 FROM choice_items WHERE kind=? AND label=?',
                           (kind, label)).fetchone()
        if row:
            raise ValueError(f'「{label}」已存在')
        code = _next_choice_code(conn, kind)
        srow = conn.execute('SELECT COALESCE(MAX(sort_order), -1) FROM choice_items '
                            'WHERE kind=?', (kind,)).fetchone()
        _upsert_choice_item(conn, kind, code, label, (srow[0] or 0) + 1, 0)
    _invalidate_choices_cache()
    return {'code': code, 'label': label}


def rename_choice_item(kind: str, code: str, new_label: str) -> int:
    """**只改 label 列** —— 这就是 ID 方案的全部意义：改名零搬运。

    orders 列值、cal_* / default_fee 配置一律不动。返回受影响订单行数（恒为 0）。
    """
    new_label = (new_label or '').strip()
    if not new_label:
        raise ValueError('名称不能为空')
    with transaction() as conn:
        dup = conn.execute('SELECT 1 FROM choice_items WHERE kind=? AND label=? '
                           'AND code!=?', (kind, new_label, code)).fetchone()
        if dup:
            raise ValueError(f'「{new_label}」已存在')
        cur = conn.execute('UPDATE choice_items SET label=?, '
                           "updated_at=datetime('now','localtime') "
                           'WHERE kind=? AND code=?', (new_label, kind, code))
        if cur.rowcount == 0:
            raise ValueError(f'未找到 {kind}/{code}')
    _invalidate_choices_cache()
    return 0


def delete_choice_item(kind: str, code: str) -> None:
    """删除项及其 cal_<mode>_<code> 颜色键（费率/平台标记随行消失，无需搬运）。"""
    with transaction() as conn:
        conn.execute('DELETE FROM choice_items WHERE kind=? AND code=?', (kind, code))
        prefix = {'source': 'cal_source_', 'commission_type': 'cal_commission_'}[kind]
        conn.execute('DELETE FROM settings WHERE key=?', (prefix + code,))
    _invalidate_choices_cache()


_CAL_PREFIX_BY_KIND = {'source': 'cal_source_', 'commission_type': 'cal_commission_'}


def _fuzzy_label_key(text: str) -> str:
    """去非文字非中日韩字符后的比较键（沿用 sync_choice_renames 的老口径）。"""
    return re.sub(r'[^\w一-鿿]', '', text or '')


def reconcile_choice_list(conn, kind: str, tokens, confirmed_deletes=None) -> dict:
    """把 choice_items 对齐到设置页提交的清单 —— **提交清单就是唯一事实源**。

    取代 sync_choice_renames（模糊改名改 orders 值）+ apply_source_deletions 的清单部分：
    卡 168 起用户枚举以 code 存储，改名只该动 `choice_items.label`，订单列一律不搬。
    tokens 允许 code 或 label 混排（新建项在前端还没有 code），提交顺序即 sort_order。
    未被提交的既有行：
      ① 去符号后与某个提交项唯一同名 → 认定是改名，只改 label、code 保留（配置零搬运）；
      ② 否则删行 + 清 `cal_<mode>_<code>`；
      ③ 但被订单引用时先看确认清单 —— 已确认则把 orders 列置空再删，未确认则保留并补回
         清单末尾（D9 防误删，原 apply_source_deletions 的语义）。
    ⚠️ 改名判定必须在「登记新行」**之前**：否则提交「微 信」（库里是「微信」）会先建出
    一行同名新行、再给旧行改名，白得一行重复 label + 一个多余的 src_NNN 码。
    在调用方事务内执行，不 commit。返回 {'codes','renamed','deleted','kept','nulled'}。
    """
    prefix = _CAL_PREFIX_BY_KIND[kind]
    column = CHOICE_REGISTRY[kind]['field']
    tokens = [t.strip() for t in (tokens or []) if isinstance(t, str) and t.strip()]
    confirmed = {x.strip() for x in (confirmed_deletes or []) if isinstance(x, str) and x.strip()}

    rows = [dict(r) for r in conn.execute(
        'SELECT id, code, label FROM choice_items WHERE kind=? ORDER BY sort_order, id',
        (kind,)).fetchall()]
    by_code = {r['code']: r for r in rows}
    by_label = {r['label']: r for r in rows}
    by_fuzzy: dict = {}
    for r in rows:
        by_fuzzy.setdefault(_fuzzy_label_key(r['label']), []).append(r)

    renamed, deleted, kept, nulled = {}, [], [], []
    ordered, seen = [], set()
    for t in tokens:
        r = by_code.get(t) or by_label.get(t)
        if r is None:
            # 先去符号后同名 → 改名（唯一未认领者）；认不出才是真新值
            cand = [c for c in by_fuzzy.get(_fuzzy_label_key(t), []) if c['code'] not in seen]
            if cand:
                r = cand[0]
                if r['label'] != t:
                    conn.execute("UPDATE choice_items SET label=?, "
                                 "updated_at=datetime('now','localtime') "
                                 'WHERE kind=? AND code=?', (t, kind, r['code']))
                    renamed[r['code']] = (r['label'], t)
                    r = dict(r, label=t)
            else:
                code = _ensure_choice_code_conn(conn, kind, t)
                if not code:
                    continue
                r = {'code': code, 'label': t}
        if r['code'] not in seen:
            seen.add(r['code'])
            ordered.append((r['code'], r['label']))

    for r in rows:
        if r['code'] in seen:
            continue
        refs = conn.execute(
            f'SELECT id FROM orders WHERE {column} = ?', (r['code'],)).fetchall()
        if refs:
            if r['code'] in confirmed:
                conn.execute(f'UPDATE orders SET {column} = \'\' WHERE {column} = ?', (r['code'],))
                nulled.append(r['code'])
            else:
                kept.append(r['code'])
                ordered.append((r['code'], r['label']))
                continue
        conn.execute('DELETE FROM settings WHERE key=?', (prefix + r['code'],))
        conn.execute('DELETE FROM choice_items WHERE kind=? AND code=?', (kind, r['code']))
        deleted.append(r['code'])

    for i, (code, _lbl) in enumerate(ordered):
        conn.execute('UPDATE choice_items SET sort_order=? WHERE kind=? AND code=?',
                     (i, kind, code))
    if deleted or renamed or nulled:
        logger.info('choice_items reconcile %s：改 %d / 删 %d / 置空 %d / 保护 %d',
                    kind, len(renamed), len(deleted), len(nulled), len(kept))
    return {'codes': [c for c, _ in ordered], 'renamed': renamed,
            'deleted': deleted, 'kept': kept, 'nulled': nulled}


def set_source_platform_fees(conn, platform_tokens, fee_map) -> int:
    """按设置页提交更新来源的平台标记与默认费率（两族 settings 键的替代物）。

    platform_tokens 未提交（None）时不动标记；提交的是**勾选框 value**，允许 code
    或 label（用 `resolve_choice_code` 归一）。fee_map 的键同理（旧版是
    `default_fee_<中文名>` 表单键，卡 168 起模板改 `default_fee_<code>`，解析器两种都认）。
    未出现的行保持原费率（表单每行都带 default_fee_<x>，正常情况下是全量）。
    在调用方事务内执行，不 commit。返回改动行数。
    """
    changed = 0
    if platform_tokens is not None:
        marks = set()
        for t in platform_tokens:
            code = resolve_choice_code('source', t.strip() if isinstance(t, str) else t)
            if code:
                marks.add(code)
        changed += conn.execute(
            "UPDATE choice_items SET is_platform=CASE WHEN code IN "
            f"({','.join('?' * len(marks)) or 'NULL'}) THEN 1 ELSE 0 END "
            "WHERE kind='source'", tuple(marks)).rowcount
    for token, fee in (fee_map or {}).items():
        code = resolve_choice_code('source', token.strip() if isinstance(token, str) else token)
        if not code:
            continue
        try:
            val = float(fee if fee not in (None, '') else 5.0)
        except (TypeError, ValueError):
            continue
        changed += conn.execute(
            "UPDATE choice_items SET default_fee_pct=?, updated_at=datetime('now','localtime') "
            "WHERE kind='source' AND code=?", (val, code)).rowcount
    return changed


def set_source_fee_rules(conn, rule_map) -> int:
    """Spec 57：按设置页提交更新来源的计费基数与取整规则。

    `rule_map` 值格式为 `fee_base|fee_rounding`（如 `net|floor_yuan`）。
    任一分量非法 → **该分量回落缺省**，整行不跳过（避免用户提交坏值时静默丢弃整行）。
    在调用方事务内执行，不 commit。返回改动行数。

    内置项（米画师）同样允许改 —— 同一平台可能同时存在橱窗单与企划单，
    基数需可切换；「不可更改」限定的是**名称**（is_builtin），不是规则。
    """
    changed = 0
    for token, raw in (rule_map or {}).items():
        code = resolve_choice_code('source', token.strip() if isinstance(token, str) else token)
        if not code:
            continue
        raw_s = str(raw or '').strip()
        # Spec 82：预设写法 `preset:<key>` → 套用 FEE_PRESETS 组合，并写入预设名 + 阶梯参数
        if raw_s.startswith('preset:'):
            key = raw_s[len('preset:'):].strip()
            preset = FEE_PRESETS.get(key)
            if preset:
                changed += conn.execute(
                    "UPDATE choice_items SET fee_base=?, fee_rounding=?, fee_preset=?, "
                    "fee_tier_json=?, updated_at=datetime('now','localtime') "
                    "WHERE kind='source' AND code=?",
                    (preset['fee_base'], preset['fee_rounding'], key,
                     preset['tier'], code)).rowcount
                continue
            # 未知预设 → 按旧格式兜底（走下方解析）
        parts = raw_s.split('|')
        fbase = (parts[0] if parts else '').strip()
        fround = (parts[1] if len(parts) > 1 else '').strip()
        if fbase not in VALID_FEE_BASES:
            fbase = FEE_BASE_GROSS
        if fround not in VALID_FEE_ROUNDINGS:
            fround = FEE_ROUNDING_CENT2
        # 普通 4 档选项 → 清空预设名与阶梯参数（用户改回手工选择）
        changed += conn.execute(
            "UPDATE choice_items SET fee_base=?, fee_rounding=?, fee_preset='', fee_tier_json='', "
            "updated_at=datetime('now','localtime') WHERE kind='source' AND code=?",
            (fbase, fround, code)).rowcount
    return changed


def fee_rule_text(fbase: str, fround: str, fee_preset: str = '') -> str:
    """Spec 57/82：规则 → 界面文案（供设置页与订单详情展示，单一真源）。"""
    if fbase == FEE_BASE_TIER:
        return '画加·2026年8月新规：≤500 元 5%，超出部分 1%'
    base_txt = {'gross': '按成交额', 'net': '按到手额'}.get(fbase, '按成交额')
    round_txt = {'cent2': '保留两位小数', 'floor_yuan': '向下取整到元',
                 'round_yuan': '四舍五入到元'}.get(fround, '保留两位小数')
    return f'{base_txt}计费 · {round_txt}'


def set_source_flags(code: str, is_platform, fee_pct) -> None:
    """写来源的平台标记与默认费率（取代 platform_sources / default_fee_<中文> 两族键）。"""
    try:
        fee = float(fee_pct if fee_pct not in (None, '') else 5.0)
    except (TypeError, ValueError):
        fee = 5.0
    with transaction() as conn:
        conn.execute('UPDATE choice_items SET is_platform=?, default_fee_pct=?, '
                     "updated_at=datetime('now','localtime') "
                     "WHERE kind='source' AND code=?",
                     (1 if is_platform else 0, fee, code))
    _invalidate_choices_cache()


# Spec 26 收款容差与笔数上限（D12② / §3.2）：
# 3000+2000 类浮点组合的 Σ笔 与应收判定统一按 ±0.01；笔数上限防误操作轰炸。
PAYMENT_EPSILON = 0.01
MAX_PAYMENTS_PER_ORDER = 50

# Spec 37 收款约定笔数上限（D3：笔数天然 1-3，留余量；与到账上限 50 解耦）
MAX_PLANS_PER_ORDER = 10


# P19-F10 choices 进程内缓存：一次渲染 inject_constants 连调 5 类 get_choices，
# 每类含 settings 读取 + auto-discover 两条 SQL，列表/看板页逐请求线性放大（诊断 P1）。
# 单用户本地场景模块级 dict 即够：无跨进程竞争；Flask 单进程多线程下最坏情况是
# 并发各自重建一次缓存，结果一致，故无锁取舍（注释备案）。
_CHOICES_CACHE: dict = {}


# ── P22a 数据备份与恢复 ──────────────────────────────────────────


def _count_orders(conn) -> int:
    """内部辅助：统计 orders 行数，异常返回 0。"""
    try:
        return conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0]
    except Exception:
        return 0


def _do_backup():
    """备份核心：copy2 当前 DB_PATH 到 get_backup_dir()，超额删最旧。
    返回 (True, 备份路径) 或 (False, 错误信息)。
    """
    try:
        backup_dir = get_backup_dir()
        os.makedirs(backup_dir, exist_ok=True)
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        name = f'orders_backup_{ts}.db'
        dst = os.path.join(backup_dir, name)
        # Spec 43 D3：改用 sqlite backup API —— copy2 只复制主库文件，会丢掉
        # WAL 中已提交但未 checkpoint 的内容，产出的备份不是最新数据。
        copy_db_file(DB_PATH, dst)
        # 保留策略：列出所有备份文件，按文件名排序，超额删最旧
        files = sorted(
            f for f in os.listdir(backup_dir)
            if f.startswith('orders_backup_') and f.endswith('.db')
        )
        while len(files) > MAX_BACKUPS:
            oldest = files.pop(0)
            oldest_path = os.path.join(backup_dir, oldest)
            try:
                os.remove(oldest_path)
            except OSError:
                logger.error('删除最旧备份失败: %s', oldest)
            # 卡 181（G2）：淘汰备份时连同其 -wal/-shm 边车一并清理
            _remove_sidecars_only(oldest_path)
        return (True, dst)
    except Exception as e:
        logger.error('备份失败: %s', e)
        return (False, str(e))


def check_data_recovery_needed() -> bool:
    """空库检测：orders==0 且备份目录存在且含备份文件 → True。
    新装用户无备份目录不误报；异常返回 False 并记日志。
    """
    try:
        backup_dir = get_backup_dir()
        if not os.path.isdir(backup_dir):
            return False
        files = [
            f for f in os.listdir(backup_dir)
            if f.startswith('orders_backup_') and f.endswith('.db')
        ]
        if not files:
            return False
        conn = get_db()
        try:
            cnt = _count_orders(conn)
        finally:
            conn.close()
        return cnt == 0
    except Exception as e:
        logger.error('空库检测异常: %s', e)
        return False


# 卡 183 D1：备份文件名时间戳 orders_backup_YYYYMMDD_HHMMSS.db（_do_backup 生成）
_BACKUP_TS_RE = re.compile(r'^orders_backup_(\d{8}_\d{6})\.db$')


def get_backup_list() -> list:
    """遍历 get_backup_dir() 内 orders_backup_*.db，按文件名倒序。
    每条: {'name','size','mtime','orders','customers','readable','time','time_source'}。
    time 为显示用备份时间：优先解析文件名时间戳（time_source='filename'），
    不符命名/日期非法回退文件 mtime（time_source='mtime'）；mtime 恒为真实文件修改时间，
    不改写既有备份文件属性。计数读取失败的损坏备份 readable=False 且计数为 None
    （不使用 -1 哨兵），仍保留在列表中由前端标注不可用；无目录返回 []。
    """
    backup_dir = get_backup_dir()
    if not os.path.isdir(backup_dir):
        return []
    result = []
    files = sorted(
        (f for f in os.listdir(backup_dir)
         if f.startswith('orders_backup_') and f.endswith('.db')),
        reverse=True
    )
    for fname in files:
        fpath = os.path.join(backup_dir, fname)
        try:
            stat = os.stat(fpath)
        except OSError as e:
            logger.error('备份文件 %s 不可读: %s', fname, e)
            continue
        size_kb = round(stat.st_size / 1024, 1)
        mtime = datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M')
        display_time, time_source = mtime, 'mtime'
        ts_match = _BACKUP_TS_RE.match(fname)
        if ts_match:
            try:
                display_time = datetime.strptime(
                    ts_match.group(1), '%Y%m%d_%H%M%S'
                ).strftime('%Y-%m-%d %H:%M')
                time_source = 'filename'
            except ValueError:
                pass
        # 临时只读连接统计行数；失败 → 显式标记不可读（卡 182 D2）
        orders = customers = None
        readable = True
        ro_conn = None
        try:
            ro_conn = sqlite3.connect(f'file:{fpath}?mode=ro', uri=True)
            ro_conn.row_factory = sqlite3.Row
            orders = ro_conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0]
            customers = ro_conn.execute('SELECT COUNT(*) FROM customers').fetchone()[0]
        except Exception as e:
            readable = False
            orders = customers = None
            logger.error('备份文件 %s 计数读取失败: %s', fname, e)
        finally:
            if ro_conn is not None:
                ro_conn.close()
            # 卡 181（G2）：只读探测会在备份目录留下 -wal/-shm 边车，探完即清
            _remove_sidecars_only(fpath)
        result.append({
            'name': fname,
            'size': size_kb,
            'mtime': mtime,
            'time': display_time,
            'time_source': time_source,
            'orders': orders,
            'customers': customers,
            'readable': readable,
        })
    return result


def create_manual_backup():
    """用户主动触发备份（无条件执行）。"""
    return _do_backup()


def delete_backup(filename):
    """删除单条备份：basename 校验防路径穿越。
    返回 (True, 消息) 或 (False, 错误信息)。
    """
    try:
        if os.path.basename(filename) != filename:
            return (False, '非法文件名')
        if not filename.startswith('orders_backup_') or not filename.endswith('.db'):
            return (False, '仅允许删除备份文件')
        backup_dir = get_backup_dir()
        fpath = os.path.join(backup_dir, filename)
        if not os.path.isfile(fpath):
            return (False, '文件不存在')
        os.remove(fpath)
        return (True, f'已删除 {filename}')
    except Exception as e:
        logger.error('删除备份失败: %s', e)
        return (False, str(e))


def _validate_sqlite_file(file_path: str) -> tuple[bool, str]:
    """校验文件是否为可正常读取的 SQLite 数据库（只读，不改文件、不建表、不迁移）。

    卡 172 D172.1：前 16 字节须严格等于 `SQLite format 3\\0`，再以只读连接执行
    `PRAGMA quick_check` 且唯一结果为 ok。不检查 orders/settings 等业务表，
    因此其他软件生成的结构完整 SQLite 也会通过——能否被 init_db 补齐由初始化流程决定。
    返回 (True, '') 或 (False, 稳定且可面向用户的错误信息)。
    """
    try:
        with open(file_path, 'rb') as f:
            header = f.read(16)
        if header != b'SQLite format 3\x00':
            return (False, '不是有效的 SQLite 数据库文件')
    except OSError as e:
        logger.error('读取候选文件头失败 %s: %s', file_path, e)
        return (False, '文件无法读取')

    conn = None
    try:
        conn = sqlite3.connect(f'file:{file_path}?mode=ro', uri=True)
        rows = conn.execute('PRAGMA quick_check').fetchall()
        if len(rows) == 1 and str(rows[0][0]).lower() == 'ok':
            return (True, '')
        detail = '; '.join(str(r[0]) for r in rows[:3]) if rows else '未知错误'
        logger.error('完整性校验未通过 %s: %s', file_path, detail)
        return (False, '数据库完整性校验未通过')
    except sqlite3.Error as e:
        logger.error('SQLite 校验失败 %s: %s', file_path, e)
        return (False, '数据库无法打开或已损坏')
    finally:
        if conn is not None:
            conn.close()


def _remove_tmp_and_sidecars(tmp_path: str) -> None:
    """删除临时库文件及其 -wal/-shm 边车（只读校验 WAL 格式库会产生边车；
    主文件被 os.replace 消费后边车仍可能孤儿残留，故三者都尝试删）。"""
    if not tmp_path:
        return
    for p in (tmp_path, tmp_path + '-wal', tmp_path + '-shm'):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError as e:
            logger.error('清理临时文件失败 %s: %s', p, e)


def _remove_sidecars_only(path: str) -> None:
    """卡 181（G2）：仅删 path 的 -wal/-shm 边车，绝不删主文件本体。
    用于 get_backup_list() 只读探测后备份目录的边车清理，以及淘汰旧备份时
    连同其边车一并删除。后缀严格匹配，不使用通配。"""
    if not path:
        return
    for p in (path + '-wal', path + '-shm'):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError as e:
            logger.error('清理备份边车失败 %s: %s', p, e)


def _rollback_to_protective(protective_path: str, db_dir: str) -> bool:
    """把本次保护性备份复制回 DB_PATH 并重跑 init_db；成功返回 True。

    任一环节（无保护备份 / 复制 / 校验 / 替换 / 初始化）失败均记日志并返回 False，
    调用方据此告知用户人工处理，不得声称数据已恢复。临时文件在 finally 清理。
    """
    if not protective_path or not os.path.isfile(protective_path):
        logger.error('自动回滚失败：无可用保护性备份')
        return False
    tmp_path = ''
    try:
        fd, tmp_path = tempfile.mkstemp(dir=db_dir, prefix='.rollback_', suffix='.db')
        os.close(fd)
        shutil.copy2(protective_path, tmp_path)
        ok, err = _validate_sqlite_file(tmp_path)
        if not ok:
            logger.error('回滚副本校验失败 %s: %s', tmp_path, err)
            return False
        os.replace(tmp_path, DB_PATH)
        # 保留 tmp_path 供 finally 清理 -wal/-shm 边车（主文件已被 replace 消费，exists 判空跳过）
        init_db()
        _invalidate_choices_cache()
        _invalidate_stage_flows_cache()
        return True
    except Exception as e:
        logger.error('自动回滚失败: %s', e)
        return False
    finally:
        _remove_tmp_and_sidecars(tmp_path)


def restore_backup(filename: str) -> tuple[bool, str]:
    """从备份恢复（卡 172 安全顺序）：源预检 → 同目录临时副本复检 → 保护性备份
    → os.replace 原子替换 → init_db；初始化失败自动回滚到本次保护性备份。
    返回 (True, 消息) 或 (False, 错误信息)。
    """
    # 守卫：路径穿越 / 非法文件名 / 不存在
    if os.path.basename(filename) != filename:
        return (False, '非法文件名')
    if not filename.startswith('orders_backup_') or not filename.endswith('.db'):
        return (False, '非法文件名')
    backup_dir = get_backup_dir()
    src = os.path.join(backup_dir, filename)
    if not os.path.isfile(src):
        return (False, '备份文件不存在')

    # 1. 源文件预检：失败立即返回，不备份、不触碰现库
    ok, err = _validate_sqlite_file(src)
    if not ok:
        logger.error('备份文件校验失败，拒绝恢复 %s: %s', src, err)
        return (False, f'备份文件无效：{err}')

    db_dir = os.path.dirname(os.path.abspath(DB_PATH))
    tmp_path = ''
    protective_path = ''
    try:
        # 2. 同目录临时副本 + 复检（防复制中断或源文件在复制期间变化）
        fd, tmp_path = tempfile.mkstemp(dir=db_dir, prefix='.restore_', suffix='.db')
        os.close(fd)
        shutil.copy2(src, tmp_path)
        ok, err = _validate_sqlite_file(tmp_path)
        if not ok:
            logger.error('临时副本复检失败 %s: %s', tmp_path, err)
            return (False, f'备份文件无效：{err}')

        # 3. 保护性备份（现库存在时），失败即停止，绝不覆盖现库
        if os.path.isfile(DB_PATH):
            bok, binfo = _do_backup()
            if not bok:
                logger.error('恢复前保护性备份失败，已取消恢复: %s', binfo)
                return (False, f'保护性备份失败，已取消恢复：{binfo}')
            protective_path = binfo

        # 4. 原子替换，避免直接覆盖过程中留下半个文件
        os.replace(tmp_path, DB_PATH)
        # 保留 tmp_path 供 finally 清理 -wal/-shm 边车（主文件已被 replace 消费，exists 判空跳过）

        # 5. 初始化（幂等迁移/补列）；失败自动回滚
        try:
            init_db()
        except Exception as init_exc:
            logger.error('恢复后初始化失败，尝试自动回滚: %s', init_exc)
            if _rollback_to_protective(protective_path, db_dir):
                return (False, '恢复失败，已自动恢复原数据库')
            return (False, '恢复失败且自动回滚失败，请保留现有文件并人工处理')

        # 6. 仅在最终成功后失效缓存
        _invalidate_choices_cache()
        _invalidate_stage_flows_cache()
        return (True, f'已从备份 {filename} 恢复')
    except Exception as e:
        logger.error('恢复备份失败: %s', e)
        return (False, str(e))
    finally:
        _remove_tmp_and_sidecars(tmp_path)


def _invalidate_choices_cache():
    """choices 缓存统一失效入口（P19-F10）。

    挂载点：update_settings（写设置唯一入口）、reconcile_choice_list / 合并函数
    （改 choice_items 行）、init_db（迁移改写数据）、create_order/create_order_with_template/
    update_order（订单写入可能带来 auto-discover 新值）。delete_order 不挂（值残留
    无害，下次任一失效点自然清理）。
    """
    _CHOICES_CACHE.clear()


def get_choices(choice_type):
    """统一读取选择列表，**返回值一律是 code**。

    Spec33 卡 160：系统枚举（stage/ddl/payment）base = CODE_TO_LABEL code 集，
    不再读 *_list settings 键；auto-discover 仍追加库内非注册表值。
    Spec33 卡 168：用户枚举（source/commission_type）base = choice_items.code，
    也不再读 *_list；auto-discover 命中未登记值时**补建行**（从"只影响下拉显示"
    升级为"补登记"），否则界面按 code 反查不到中文、筛选按中文查不到单。
    """
    # 系统枚举：base = CODE_TO_LABEL code 集（不读 *_list）
    if choice_type in ('stage', 'ddl', 'payment'):
        base = list(CODE_TO_LABEL.get(choice_type, {}).keys())
        default_set = set(base)
        # auto-discover：追加库内非注册表值（自定义阶段/脏值）
        field = CHOICE_REGISTRY.get(choice_type, {}).get('field')
        if field:
            try:
                conn = get_db()
                rows = conn.execute(
                    f"SELECT DISTINCT {field} FROM orders WHERE {field} IS NOT NULL AND {field} != ''"
                ).fetchall()
                conn.close()
                for r in rows:
                    v = r[0] if isinstance(r, tuple) else r[field]
                    # 只添加不在 base 中且不是已知 code 的值
                    if v and v not in base and v not in default_set:
                        base.append(v)
            except Exception:
                pass
        # 合并保序去重
        seen, merged = set(), []
        for v in base:
            if v and v not in seen:
                seen.add(v)
                merged.append(v)
        _CHOICES_CACHE[choice_type] = merged
        return list(merged)

    # 用户枚举（source/commission_type）：base = choice_items.code（按 sort_order, id）
    reg = CHOICE_REGISTRY.get(choice_type, {})

    cached = _CHOICES_CACHE.get(choice_type)
    if cached is not None:
        return list(cached)

    base = [r['code'] for r in get_choice_rows(choice_type)]

    # auto-discover：库内出现但未登记的值 **补建行** 后并入（spec §5.1）。
    # 老逻辑只把原值塞进列表（界面显示中文、筛选却传中文），是卡 168 修的那个洞。
    field = reg.get('field')
    if field:
        try:
            conn = get_db()
            rows = conn.execute(
                f"SELECT DISTINCT {field} FROM orders WHERE {field} IS NOT NULL AND {field} != ''"
            ).fetchall()
            conn.close()
            for r in rows:
                v = r[0] if isinstance(r, tuple) else r[field]
                if not v:
                    continue
                code = enum_code(choice_type, v)
                if code is None:
                    code = ensure_choice_code(choice_type, v)
                if code and code not in base:
                    base.append(code)
        except Exception as e:
            logger.error('get_choices(%s) auto-discover 失败：%s', choice_type, e)

    seen, merged = set(), []
    for v in base:
        if v and v not in seen:
            seen.add(v)
            merged.append(v)
    _CHOICES_CACHE[choice_type] = merged
    return list(merged)


def get_paid_statuses():
    """已收款状态（系统锁定）"""
    return PAID_STATUSES


def get_received_statuses():
    """Spec 72 卡 337：详情页「已收/已交」展示判定集合（deposit_paid / settled）。
    模板经 template global 走此单一来源，避免手写 `['deposit_paid','settled']`。"""
    return RECEIVED_STATUSES


def get_archive_paid_statuses():
    """归档判定的收款状态（系统锁定，P19-F1：含免收；与收入统计集合拆分）"""
    return ARCHIVE_PAID_STATUSES


# P19-F2 终态元数据：位置魔法（stages[-2]/stages[-1]、ddl[0..4]）的确定性替代。
# stage/ddl 注册表均 editable=False（系统锁定，标准值固定）；get_choices auto-discover
# 从 orders 表追加的非标准阶段/DDL 值不在本表注册，一律视为非终态，不影响判定。
STAGE_META = {
    'pending':   {'terminal': False, 'kind': None,     'progress': 0},
    'sketch':    {'terminal': False, 'kind': None,     'progress': 20},
    'lineart':   {'terminal': False, 'kind': None,     'progress': 40},
    'detail':    {'terminal': False, 'kind': None,     'progress': 60},
    'finish':    {'terminal': False, 'kind': None,     'progress': 80},
    'completed': {'terminal': True,  'kind': 'done',   'progress': 100},
    'cancelled': {'terminal': True,  'kind': 'refund', 'progress': 100},
}

DDL_STATUS_META = {
    'normal':  {'kind': 'normal',  'label': '正常',     'emoji': ''},
    'due':     {'kind': 'due',    'label': '即将到期',  'emoji': ''},
    'overdue': {'kind': 'overdue','label': '逾期',      'emoji': '\U0001f534'},
    'done':    {'kind': 'done',   'label': '已完成',    'emoji': '\u2705'},
    'refund':  {'kind': 'refund', 'label': '已退单',    'emoji': ''},
}


def is_terminal_stage(stage: str) -> bool:
    """是否终态阶段（完成/退单）；auto-discover 的非标准阶段一律非终态。
    兼容读：内部先过 enum_code_or_raw，对未迁移的中文值同样工作。"""
    code = enum_code_or_raw('stage', stage)
    return bool(STAGE_META.get(code, {}).get('terminal'))


def is_refund_stage(stage: str) -> bool:
    """是否退单类终态。
    兼容读：内部先过 enum_code_or_raw。"""
    code = enum_code_or_raw('stage', stage)
    return STAGE_META.get(code, {}).get('kind') == 'refund'


def get_done_stage() -> str:
    """完成类终态的 code"""
    for name, m in STAGE_META.items():
        if m.get('kind') == 'done':
            return name
    return 'completed'


def get_refund_stage() -> str:
    """退单类终态的 code"""
    for name, m in STAGE_META.items():
        if m.get('kind') == 'refund':
            return name
    return 'cancelled'


def get_terminal_stages() -> set:
    """终态阶段集合（供 SQL NOT IN / 成员判定用）"""
    return {name for name, m in STAGE_META.items() if m.get('terminal')}


def get_stage_progress(stage: str, order=None) -> int:
    """阶段进度百分比（Spec12：快照优先链）。
    查找顺序：本单快照 stage_flow → STAGE_META → 退单=100 / 未知=0。
    order 可为 dict/Row/dataclass；传 None 时退化为仅查 STAGE_META。
    兼容读：STAGE_META 查找前先过 enum_code_or_raw。
    """
    # 1. 快照命中
    if order is not None:
        snap = get_order_stage_flow(order)
        for s in snap:
            if s['name'] == stage:
                p = _to_int(s.get('progress'))
                if p is not None:
                    return p
    # 2. STAGE_META 兜底（含退单=100、未知=0）
    code = enum_code_or_raw('stage', stage)
    return int(STAGE_META.get(code, {}).get('progress', 0))


def get_ddl_status(kind: str) -> str:
    """按语义 kind 取 DDL 状态 code（normal/due/overdue/done/refund）"""
    for code, m in DDL_STATUS_META.items():
        if m.get('kind') == kind:
            return code
    return 'normal'


# ═══════════════════════════════════════════════════════════
# Spec12 阶段流程预设（stage_flows）
# 锁定三锚点：pending(0)/completed(100) 为每条流程的首尾；cancelled 独立终态，不进流程
# 订单 orders.stage_flow 存本单快照 JSON，改设置预设不影响历史订单
# ═══════════════════════════════════════════════════════════

_STAGE_FLOWS_CACHE = None  # 进程内缓存（None 表示未加载）

# 锁定锚点（不可改名/改百分比，前端/后端强校验）
ANCHOR_FIRST_NAME = 'pending'
ANCHOR_FIRST_PROGRESS = 0
ANCHOR_LAST_NAME = 'completed'
ANCHOR_LAST_PROGRESS = 100


def _invalidate_stage_flows_cache():
    """stage_flows 缓存统一失效入口（挂载点：save_stage_flows / init_db 迁移后）"""
    global _STAGE_FLOWS_CACHE
    _STAGE_FLOWS_CACHE = None


def _default_stage_flows() -> list:
    """默认流程（与 _ensure_default_settings 写入的兜底值保持一致）"""
    return [
        {'name': '默认流程', 'stages': [
            {'name': 'pending',   'progress': ANCHOR_FIRST_PROGRESS},
            {'name': 'sketch',    'progress': 20},
            {'name': 'lineart',   'progress': 40},
            {'name': 'detail',    'progress': 60},
            {'name': 'finish',    'progress': 80},
            {'name': 'completed', 'progress': ANCHOR_LAST_PROGRESS},
        ]},
    ]


def get_stage_flows() -> list:
    """读取全部流程预设；返回 list[{'name':str,'stages':[{'name':str,'progress':int}]}]。
    优先进程内缓存；解析失败/空则回退 _default_stage_flows。
    """
    global _STAGE_FLOWS_CACHE
    if _STAGE_FLOWS_CACHE is not None:
        return [dict(f, stages=[dict(s) for s in f['stages']]) for f in _STAGE_FLOWS_CACHE]
    try:
        settings = get_all_settings()
        raw = settings.get('stage_flows', '')
        flows = json.loads(raw) if raw else []
    except Exception:
        flows = []
    if not flows or not isinstance(flows, list):
        flows = _default_stage_flows()
    # 校验过的才缓存（脏数据也兜底）
    _STAGE_FLOWS_CACHE = flows
    return [dict(f, stages=[dict(s) for s in f['stages']]) for f in flows]


def _normalize_stage_name(raw) -> str:
    """中间阶段名归一（无连接版，仅供非事务调用方）：strip → 能识别成 stage code
    （含「色稿」等全部中文旧标签）就转 code → 否则原样返回（自定义名）。
    复用 enum_code_or_raw，绝不靠字符集猜。"""
    if not isinstance(raw, str):
        return raw
    return enum_code_or_raw('stage', raw.strip())


def _ensure_stage_code_conn(conn, raw):
    """Spec 56：中间阶段名归一（**事务内版**）——先 enum_code_or_raw 识别系统 code/旧标签，
    认不出且非保留字 → `_ensure_choice_code_conn` 分配 `stg_NNN` code 并建 choice_items 行；
    保留字/空/非串原样返回，交上层 `validate_stage_flow` 拒绝（D24：自定义阶段必获 code）。
    """
    if not isinstance(raw, str):
        return raw
    name = raw.strip()
    code = enum_code_or_raw('stage', name)
    if code != name:                 # 识别为系统 code 或已知旧标签 → 已是 code
        return code
    if not name or is_reserved_token(name):
        return name                  # 保留字/空：原样交上层拒绝
    return _ensure_choice_code_conn(conn, 'stage', name) or name


def normalize_and_validate_flows_conn(conn, flows: list) -> list:
    """事务内归一中间阶段名为 code 并逐条校验；任一非法抛 ValueError。

    调用方须将其包在 `transaction()` 连接内——非法时调用方事务回滚，归一途中分配的
    stg code 一并撤销。save_stage_flows 与卡 264 统一保存共用此入口，确保两条写入
    路径的校验口径逐字一致（D18 单一真源）。
    """
    normalized = []
    for f in flows:
        stages = f.get('stages', [])
        last_idx = len(stages) - 1
        new_stages = []
        for idx, s in enumerate(stages):
            # 仅归一中间阶段名；首尾锚点必须已是 pending/completed 原值
            if isinstance(s, dict) and 0 < idx < last_idx:
                raw = s.get('name')
                code = _ensure_stage_code_conn(conn, raw)
                # 卡 268 F5：空阶段名原本落库后由 validate 报「第 N 项结构非法」，用户无法定位。
                # 这里给出指名错误（save_err 横幅可直接照读）。
                # 注意：`stg_NNN` 形态的既有 code 必须继续放行——历史流程可能引用
                # choice_items 已不存在的旧自定义 code，保存时不应因此整笔失败。
                if not isinstance(code, str) or not code.strip():
                    raise ValueError(f"第 {idx + 1} 个阶段名称不能为空，请填写名称或删除该阶段")
                s = dict(s, name=code)
            new_stages.append(s)
        normalized.append(dict(f, stages=new_stages))
    for f in normalized:
        ok, msg = validate_stage_flow(f.get('stages', []))
        if not ok:
            raise ValueError(f"流程「{f.get('name','')}」校验失败：{msg}")
    return normalized


def save_stage_flows(flows: list) -> None:
    """保存流程预设。Spec 56：中间阶段名在**同一事务**内归一为 code（自定义名分配
    `stg_NNN`），再逐条 validate，任一失败整体回滚（半途分配的 code 一并撤销）。
    归一在查重之前，令「色稿」与 sketch 落库同值 → 二者并存触发重复错误。
    成功后写 settings 并统一失效缓存（保证 stage 选择列表 auto-discover 与新流程同步）。
    """
    with transaction() as conn:
        normalized = normalize_and_validate_flows_conn(conn, flows)
        update_settings({'stage_flows': json.dumps(normalized, ensure_ascii=False)}, conn=conn)
    _invalidate_stage_flows_cache()


def _migrate_stage_codes(conn=None) -> int:
    """Spec 56：历史数据迁移——存量裸中文 `current_stage` 批量分配 code 并回写（幂等）。

    在调用方连接上执行；`conn=None` 时自开事务（升级路径经 `_upgrade_with_swap` 在副本上调用）。
    对每个「非系统 stage code 且非 stg_/src_/cmt_ ID 形态」的值 → `_ensure_choice_code_conn`
    分配 code 并 UPDATE；已是 code 的跳过（幂等）。**只改数据值、schema 零改动**（D13 只加不改）。
    返回迁移条数。
    """
    own = conn is None
    if own:
        with transaction() as c:
            return _migrate_stage_codes_conn(c)
    return _migrate_stage_codes_conn(conn)


def _migrate_stage_codes_conn(conn) -> int:
    migrated = 0
    try:
        rows = conn.execute(
            "SELECT id, current_stage FROM orders "
            "WHERE current_stage IS NOT NULL AND current_stage != ''").fetchall()
    except Exception:
        return 0
    system_codes = set(CODE_TO_LABEL.get('stage', {}))
    for r in rows:
        oid = r['id'] if not isinstance(r, tuple) else r[0]
        v = r['current_stage'] if not isinstance(r, tuple) else r[1]
        if not isinstance(v, str) or not v:
            continue
        if v in system_codes or _ID_CODE_RE.match(v):
            continue  # 已是系统 code 或 ID 形态 → 幂等跳过
        code = _ensure_choice_code_conn(conn, 'stage', v)
        if code and code != v:
            conn.execute("UPDATE orders SET current_stage = ? WHERE id = ?", (code, oid))
            migrated += 1
    if migrated:
        logger.info('Spec 56 stage code 迁移：%d 单裸中文阶段归为 code', migrated)
    return migrated


def validate_stage_flow(stages) -> tuple:
    """校验单条流程的阶段列表。返回 (ok: bool, msg: str)。
    规则：
    - stages 必须是 list，且至少 2 项（首尾锚点）
    - 首项 = {pending, 0}；末项 = {completed, 100}
    - 中间项：0 < progress < 100，严格递增
    - 名称：非空、流程内不重复
    - 中间阶段名（Spec33 D18 范围澄清，卡171）：
      · 允许引用内置阶段 code（sketch/lineart/detail/finish 等非终态 stage code）——
        出厂默认流程本就是这些 code，D18 从未禁止流程引用内置阶段；
      · 终态 stage code（completed/cancelled）不得出现在中间（退单在中间会误触发
        自动归档/退款判断）；
      · 仍拒绝其他类别保留字 / 旧标签（防真自定义阶段名撞 code，D18 对自定义名继续生效）。
    """
    if not isinstance(stages, list) or len(stages) < 2:
        return (False, "至少需要 2 个阶段（首尾锚点）")
    first, last = stages[0], stages[-1]
    if not isinstance(first, dict) or not isinstance(last, dict):
        return (False, "阶段结构非法（需要 {name, progress}）")
    # 锚点校验
    if first.get('name') != ANCHOR_FIRST_NAME:
        return (False, f"首阶段必须为「{enum_label('stage', ANCHOR_FIRST_NAME)}」")
    if _to_int(first.get('progress')) != ANCHOR_FIRST_PROGRESS:
        return (False, f"首阶段进度必须为 {ANCHOR_FIRST_PROGRESS}%")
    if last.get('name') != ANCHOR_LAST_NAME:
        return (False, f"末阶段必须为「{enum_label('stage', ANCHOR_LAST_NAME)}」")
    if _to_int(last.get('progress')) != ANCHOR_LAST_PROGRESS:
        return (False, f"末阶段进度必须为 {ANCHOR_LAST_PROGRESS}%")
    # 遍历校验（Spec33 D18 范围澄清，卡171：中间阶段放行内置 stage code）
    reserved = RESERVED_ENUM_CODES
    stage_codes = CODE_TO_LABEL.get('stage', {})
    seen = {ANCHOR_FIRST_NAME, ANCHOR_LAST_NAME}
    prev = ANCHOR_FIRST_PROGRESS
    for i, s in enumerate(stages):
        if not isinstance(s, dict):
            return (False, f"第 {i+1} 项结构非法")
        name = (s.get('name') or '').strip()
        if not name:
            return (False, f"第 {i+1} 项名称为空")
        progress = _to_int(s.get('progress'))
        if progress is None:
            return (False, f"第 {i+1} 项进度非法")
        # 首末锚点单独校验，中间项走下面这套
        if i != 0 and i != len(stages) - 1:
            if is_terminal_stage(name):
                return (False, f"阶段名「{enum_label('stage', name)}」为终态阶段，不能作为中间阶段")
            if name not in stage_codes and name in reserved:
                return (False, f"阶段名「{enum_label('stage', name)}」为系统保留字，不可用作自定义阶段名")
            if name in seen:
                return (False, f"阶段名「{name}」重复")
            if not (prev < progress < ANCHOR_LAST_PROGRESS):
                return (False, f"第 {i+1} 项进度必须严格递增且在 0-100 之间")
        seen.add(name)
        prev = progress
    return (True, '')


def _to_int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# ═══════════════════════════════════════════════════════════
# Spec 62 卡 264（T62.13）：阶段引用明细 / 同流程迁移 / 流程停用
# 服务器重算引用，不信任前端计数；迁移只改 current_stage，不重写历史路径。
# ═══════════════════════════════════════════════════════════

def _flow_stage_codes(flow_name: str) -> list[str]:
    """取指定流程的阶段 code 序列；流程名不存在返回空列表。"""
    for f in get_stage_flows():
        if f.get('name') == flow_name:
            return [s.get('name') for s in f.get('stages', []) if isinstance(s, dict)]
    return []


def list_stage_refs(flow_name: str, stage: str, flow_id: str | None = None) -> list[dict]:
    """服务器重算：列出「使用指定流程且当前阶段=stage」的订单明细。

    返回 `[{id, project_name, customer_name, current_stage, is_archived}]`。

    Spec 84 阶段 0 修复：原实现只按 `current_stage` 匹配，同名阶段（如插画/默认流程
    都有 sketch）会把「实际归属其它流程」的订单误计为「正在使用」，导致删除被错误拦截。
    现改为按 `resolve_order_stage_flow` 解析出的**真实归属**过滤：
      - 订单解析出的 `flow_name` 必须等于目标流程名（区分不同名流程，兼容无快照订单
        回退出厂默认流程——因出厂默认流程名与目标名一致时仍能正确命中）；
      - 若调用方额外传入 `flow_id`（删除保护前端已带），则仅在「解析出的 flow_id 精确
        等于目标 id」时命中，用于区分同名流程（如两条「测试流程」）。
    只读，零写入。
    """
    stage_code = enum_code_or_raw('stage', stage)
    flows = _v1_flows_to_v2(get_stage_flows())

    # 定位目标流程（用于阶段码预判 + 精确 flow_id 消歧）
    if flow_id:
        target = next((f for f in flows if f.get('id') == flow_id), None)
    else:
        target = next((f for f in flows if f.get('name') == flow_name), None)
    if target is None:
        return []
    # 阶段须属于目标流程；否则该流程下不可能有订单处于此阶段 → 空明细。
    if stage_code not in [s.get('id') for s in target.get('stages', [])]:
        return []

    out = []
    for o in list_orders({'archived': None, 'per_page': 0}):
        # 当前阶段先粗筛（快于对每单跑 resolver）
        if enum_code_or_raw('stage', o.get('current_stage')) != stage_code:
            continue
        try:
            res = _stage_flow.resolve_order_stage_flow(o, flows=flows)
        except Exception:
            continue
        if flow_id:
            # 同名流程消歧：精确按 flow_id 命中（解析出的真实归属 id）
            if (res.get('flow_id') or get_default_flow_id() or 'flow_default') != flow_id:
                continue
        else:
            # 按流程名命中：区分不同名流程；无快照订单回退出厂默认流程（flow_default），
            # 其名称与目标一致（如「默认流程」）时仍正确计入。
            if (res.get('flow_name') or '') != flow_name:
                continue
        out.append({
            'id': o.get('id'),
            'project_name': o.get('project_name') or '',
            'customer_name': o.get('customer_name') or '',
            'current_stage': res.get('current_stage_id') or o.get('current_stage'),
            'is_archived': bool(o.get('is_archived')),
        })
    return out


def migrate_stage(order_ids: list[int], from_stage: str, to_stage: str,
                  flow_name: str) -> dict:
    """同流程阶段迁移（T62.13）。

    约束（任一不满足抛 ValueError，零写入）：
    - to_stage 必须属于 flow_name 流程（同流程约束）
    - 每个订单当前阶段须等于 from_stage，且其快照包含 to_stage
    - 只 UPDATE current_stage（+ updated_at），不重写 stage_flow 快照、不动金额/归档
    """
    codes = _flow_stage_codes(flow_name)
    if not codes:
        raise ValueError(f'流程「{flow_name}」不存在')
    from_code = enum_code_or_raw('stage', from_stage)
    to_code = enum_code_or_raw('stage', to_stage)
    if to_code not in codes:
        raise ValueError(f'目标阶段「{to_stage}」不属于流程「{flow_name}」（禁止跨流程迁移）')
    if from_code == to_code:
        raise ValueError('来源阶段与目标阶段相同，无需迁移')
    if not order_ids:
        raise ValueError('未选择任何订单')
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with transaction() as conn:
        ids = [int(x) for x in order_ids]
        placeholders = ','.join('?' for _ in ids)
        rows = conn.execute(
            f"SELECT id, current_stage, stage_flow FROM orders WHERE id IN ({placeholders})",
            ids).fetchall()
        if len(rows) != len(ids):
            raise ValueError('部分订单不存在，迁移取消')
        for r in rows:
            cur_code = enum_code_or_raw('stage', r['current_stage'])
            if cur_code != from_code:
                raise ValueError(f"订单 {r['id']} 当前阶段不是「{from_stage}」，迁移取消")
            snap = get_order_stage_flow({'stage_flow': r['stage_flow']})
            snap_codes = [enum_code_or_raw('stage', s['name']) for s in snap]
            if to_code not in snap_codes:
                raise ValueError(f"订单 {r['id']} 的流程快照不含「{to_stage}」，迁移取消")
        # 全部校验通过 → 单语句只改 current_stage
        conn.execute(
            f"UPDATE orders SET current_stage = ?, updated_at = ? "
            f"WHERE id IN ({placeholders})", [to_code, now] + ids)
    return {'success': True, 'updated': len(ids), 'to_stage': to_code}


def set_stage_flow_enabled(flow_name: str, enabled: bool, flow_id: str | None = None) -> dict:
    """使用中流程只能停用（不删除）：在流程预设上打 enabled 标记，零订单改写。

    Spec 84 阶段 0：`flow_id` 精确区分同名流程（删除保护的停用分支会传）；未传时
    回退按 name 定位第一条（兼容旧调用）。
    """
    flows = get_stage_flows()
    v2 = _v1_flows_to_v2(flows)
    if flow_id:
        target_v2 = next((f for f in v2 if f.get('id') == flow_id), None)
        target = None
        if target_v2 is not None:
            # 找到 v2 对应下标的 v1 流程（名称匹配，同名取第一条仍可能歧义，故用 id 对应的下标）
            idx = v2.index(target_v2)
            target = flows[idx] if idx < len(flows) else None
    else:
        target = next((f for f in flows if f.get('name') == flow_name), None)
    if target is None:
        raise ValueError(f'流程「{flow_name}」不存在')
    for f in flows:
        # Spec 84 阶段 0：同名流程只停用目标那一条（按 id 精确），其余同名不误伤
        if flow_id:
            fid = _v1_flows_to_v2([f])[0].get('id') if f else None
            if fid == flow_id:
                f['enabled'] = bool(enabled)
        elif f.get('name') == flow_name:
            f['enabled'] = bool(enabled)
    save_stage_flows(flows)
    return {'success': True, 'flow_name': flow_name, 'flow_id': flow_id or '',
            'enabled': bool(enabled)}


def get_order_stage_flow(order) -> list:
    """取本单阶段快照（仅 stages 列表）。order 可为 dict/Row/dataclass。
    优先级：orders.stage_flow JSON → 默认流程第一条的 stages。解析失败/损坏回退默认。
    """
    # Spec 62 卡 262（T62.6）：统一收敛到 resolver——卡 261 的固定默认回退与越界
    # 判定由此单一入口承担，输出保持 v1 形状 {name,progress} 兼容全部现有消费者。
    result = _stage_flow.resolve_order_stage_flow(order)
    return [{'name': s.get('raw_id', s.get('id')), 'progress': s.get('progress', 0)}
            for s in result.get('stages', [])]


# ── Spec 62 卡 262：v2 流程/快照读取适配（纯增量，不切换现有写路径）────────
# 读取器同时兼容 v1 数组与 v2 对象，归一为 v2 形状；写路径的 v2 序列化在
# 卡 263（迁移）/ 卡 264（设置）/ 卡 266（表单联动）按阶段启用，避免中间态破坏页面。

def _v2_default_flows() -> list:
    """出厂默认流程 → v2 形状（供 resolver 回退用，非用户预设）。"""
    out = []
    for fi, f in enumerate(_default_stage_flows()):
        stages = []
        for s in f['stages']:
            sid = s['name']
            kind = 'start' if sid == ANCHOR_FIRST_NAME else (
                'done' if sid == ANCHOR_LAST_NAME else 'work')
            stages.append({'id': sid, 'label': enum_label('stage', sid),
                           'kind': kind, 'progress': _to_int(s['progress']) or 0,
                           'locked': kind in ('start', 'done')})
        out.append({'version': 2, 'id': 'flow_default' if fi == 0 else f'flow_default_{fi}',
                    'name': f['name'], 'enabled': True, 'stages': stages})
    return out


def _resolver_default_flows() -> list:
    """卡 269：resolver 回退源——用户设置了默认流程就用它，否则出厂默认。

    与卡 261 的约束不冲突：卡 261 防的是「回退到用户第一条预设」导致历史订单随
    用户增删流程漂移；这里只认**用户显式设定**的 `default_flow_id`，未设定时仍是
    出厂默认，行为与卡 261 完全一致。
    """
    fid = get_default_flow_id()
    if fid:
        try:
            for f in _v1_flows_to_v2(get_stage_flows()):
                if f.get('id') == fid:
                    return [f]
        except Exception as e:
            logging.error('默认流程解析失败（回退出厂默认）：%s', e)
    return _v2_default_flows()


def get_default_flow_id() -> str:
    """用户设定的默认流程 id（settings.default_flow_id）；未设置或流程已不存在 → ''。"""
    try:
        raw = (get_all_settings() or {}).get('default_flow_id') or ''
    except Exception:
        return ''
    fid = str(raw).strip()
    if not fid:
        return ''
    try:
        ids = {f.get('id') for f in _v1_flows_to_v2(get_stage_flows())}
    except Exception:
        return ''
    return fid if fid in ids else ''


def set_default_flow_id(flow_id: str) -> dict:
    """把指定流程设为默认流程（空串 = 清除，回退出厂默认）。

    流程必须存在；已停用的流程不允许设为默认（避免新订单落到不可见流程）。
    """
    fid = (flow_id or '').strip()
    if not fid:
        update_settings({'default_flow_id': ''})
        return {'success': True, 'default_flow_id': ''}
    flows = _v1_flows_to_v2(get_stage_flows())
    target = next((f for f in flows if f.get('id') == fid), None)
    if target is None:
        raise ValueError('流程不存在或已删除')
    if target.get('enabled') is False:
        raise ValueError('已停用的流程不能设为默认流程')
    update_settings({'default_flow_id': fid})
    return {'success': True, 'default_flow_id': fid, 'flow_name': target.get('name', '')}


def _v1_flows_to_v2(v1: list) -> list:
    """v1 预设数组 → v2 形状：分配稳定 flow id（按序 flow_001…）+ 阶段 id/label/kind。

    卡 268 F5：label 走 `get_stage_label_map()`（含自定义 stg_ 中文名），避免
    看板列头 / 卡片 / 配色分组把自定义阶段显示成裸 code。
    """
    label_map = get_stage_label_map()
    out = []
    for fi, f in enumerate(v1):
        stages = []
        for s in f.get('stages', []):
            sid = enum_code_or_raw('stage', s.get('name'))
            kind = 'start' if sid == ANCHOR_FIRST_NAME else (
                'done' if sid == ANCHOR_LAST_NAME else 'work')
            stages.append({'id': sid, 'label': s.get('label') or label_map.get(sid) or enum_label('stage', sid),
                           'kind': kind, 'progress': _to_int(s.get('progress')) or 0,
                           'locked': kind in ('start', 'done')})
        out.append({'version': 2, 'id': f.get('id') or f'flow_{fi + 1:03d}',
                    'name': f.get('name', ''), 'enabled': f.get('enabled', True),
                    'stages': stages})
    return out


def parse_stage_flows_v2(raw) -> list:
    """读取 settings.stage_flows 原始值，兼容 v1/v2 → 归一为 v2 形状列表。

    损坏 JSON 显式抛 ValueError（由调用方决定如何提示），不静默回退用户流程。
    """
    if isinstance(raw, (dict, list)):
        data = raw
    elif isinstance(raw, str) and raw:
        data = json.loads(raw)  # 损坏 → ValueError
    else:
        data = []
    if not isinstance(data, list):
        raise ValueError('stage_flows 必须是数组')
    if not data:
        return []
    if data[0].get('version') == 2:
        return [dict(f) for f in data]
    return _v1_flows_to_v2(data)


def parse_order_snapshot_v2(raw) -> dict:
    """读取订单 stage_flow 原始值，兼容 v1 数组 / v2 对象 → v2 快照形状。

    返回 {'flow_id': str|None, 'stages': [{'id','progress'}]}。
    """
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, list):
        data = {'flow_id': None, 'stages': raw}
    elif isinstance(raw, str) and raw:
        data = json.loads(raw)
        if isinstance(data, list):
            data = {'flow_id': None, 'stages': data}
    else:
        data = {}
    if not isinstance(data, dict):
        return {'flow_id': None, 'stages': []}
    stages = []
    for s in data.get('stages', []):
        if not isinstance(s, dict):
            continue
        sid = s.get('id') or enum_code_or_raw('stage', s.get('name'))
        stages.append({'id': sid, 'progress': _to_int(s.get('progress')) or 0})
    return {'flow_id': data.get('flow_id'), 'stages': stages}


def get_order_stage_flow_v2(order) -> dict:
    """订单阶段流程统一解析（card 262 接入点，转发 services resolver）。"""
    flows = parse_stage_flows_v2(get_all_settings().get('stage_flows', ''))
    return _stage_flow.resolve_order_stage_flow(order, flows=flows)


def get_order_stage_names(order) -> list:
    """便捷：本单快照阶段名列表（含锚点，不含退单）。看板快速切换按钮用。"""
    return [s['name'] for s in get_order_stage_flow(order)]


def parse_stage_flow_from_form(raw) -> str | None:
    """表单 stage_flow 字段（JSON 字符串）解析。
    返回解析后的 JSON 字符串（保持字符串形式供 db 层落库），或 None（未提供/空串）。
    解析失败或校验不通过抛 ValueError，调用方应返回 400。

    卡 268 F6：接受两种形状——
    - v1 数组 `[{name,progress}]`（历史表单/历史快照）；
    - v2 对象 `{version:2, flow_id, stages:[{id,progress}]}`（编辑页切流程时由前端生成）。
      v2 必须保留 `flow_id`，否则 resolver 认不出订单归属流程（原缺陷根因）。
    统一按 v1 形状跑 `validate_stage_flow`（同一条校验真源），再按原形状回写。
    """
    if raw is None:
        return None
    s = raw if isinstance(raw, str) else str(raw)
    s = s.strip()
    if not s:
        return None
    try:
        data = json.loads(s)
    except Exception as e:
        raise ValueError(f"stage_flow JSON 非法：{e}")

    if isinstance(data, dict):
        if data.get('version') != 2:
            raise ValueError('stage_flow 对象必须带 version:2')
        stages = data.get('stages')
        if not isinstance(stages, list):
            raise ValueError('stage_flow.stages 必须是数组')
        v1 = []
        for st in stages:
            if not isinstance(st, dict):
                raise ValueError('stage_flow.stages 项必须是对象')
            v1.append({'name': st.get('id') or st.get('name'),
                       'progress': st.get('progress', 0)})
        ok, msg = validate_stage_flow(v1)
        if not ok:
            raise ValueError(msg)
        out = {'version': 2, 'flow_id': data.get('flow_id') or None,
               'stages': [{'id': st.get('id') or st.get('name'),
                           'progress': int(st.get('progress') or 0)} for st in stages]}
        return json.dumps(out, ensure_ascii=False)

    if not isinstance(data, list):
        raise ValueError("stage_flow 必须是数组或 v2 快照对象")
    ok, msg = validate_stage_flow(data)
    if not ok:
        raise ValueError(msg)
    # 重新序列化为规范 JSON（去多余空格/转义），统一落库
    return json.dumps(data, ensure_ascii=False)


def _paid_status_sql(field='payment_status'):
    """生成已收款状态的 SQL IN 条件 + 参数列表"""
    paid = get_paid_statuses()
    placeholders = ','.join(['?' for _ in paid])
    return f"{field} IN ({placeholders})", list(paid)


def _ensure_default_settings(conn):
    """确保 settings 表中有默认值"""
    defaults = {
        'theme_bg': '#f9f9f7',
        'theme_surface': '#fcfcfb',
        'theme_sidebar': '#f5f4f1',
        'theme_text': '#0b0b0b',
        'theme_text_secondary': '#52514e',
        'theme_border': '#e1e0d9',
        'theme_accent': '#0b0b0b',
        'theme_link': '#2a78d6',
        'theme_success': '#0ca30c',
        'theme_warning': '#fab219',
        'theme_danger': '#d03b3b',
        'stage_pending': '#898781',
        'stage_sketch': '#2a78d6',
        'stage_lineart': '#1baf7a',
        'stage_detail': '#eda100',
        'stage_finish': '#4a3aa7',
        'stage_completed': '#008300',
        'stage_cancelled': '#e34948',
        # 外观设置
        'font_size': '16px',
        'font_family': 'system',
        # ⚠️ 卡 168：`source_list` / `platform_sources` / `payment_status_list` /
        # `commission_type_list` 四个中文键**禁止**再写入默认值。迁移引擎 M12/M13/M14
        # 已把它们删掉（值进了 choice_items.code / is_platform 列），这里每次启动
        # INSERT OR IGNORE 等于把键复活，随即被 apply_legacy_source_settings 当成
        # 用户最新配置回写列 —— 实测米画师平台标记被 0→1 漂移、新建单凭空预填 5% 费率。
        # Calendar color palettes (per mode) — validated against dataviz reference
        # 卡 169 D-3：键后缀一律 code（与 M8-M10 的换键结果、CALENDAR_PALETTES、
        # 设置页着色面板、`_build_theme_css` 读链四处对齐）。此前留中文后缀，导致
        # 每次启动 INSERT OR IGNORE 把 M8 已删的中文键复活成默认色，而取色中文优先
        # → 用户自定的 7 个阶段色被默认值盖掉。
        'cal_source_mihuashi': '#2a78d6',
        'cal_source_bili': '#1baf7a',
        'cal_source_wechat': '#eda100',
        'cal_source_other': '#008300',
        'cal_stage_pending': '#898781',
        'cal_stage_sketch': '#2a78d6',
        'cal_stage_lineart': '#1baf7a',
        'cal_stage_detail': '#eda100',
        'cal_stage_finish': '#4a3aa7',
        'cal_stage_completed': '#008300',
        'cal_stage_cancelled': '#e34948',
        'cal_ddl_normal': '#0ca30c',
        'cal_ddl_due': '#fab219',
        'cal_ddl_overdue': '#d03b3b',
        'cal_ddl_done': '#898781',
        'cal_payment_deposit_paid': '#2a78d6',
        'cal_payment_unpaid': '#fab219',
        'cal_payment_settled': '#0ca30c',
        'cal_payment_waived': '#008300',
        # Spec12 阶段流程预设：JSON 数组，每项为一条流程（中间阶段由 STAGE_META 非终态派生）
        'stage_flows': json.dumps([
            {'name': '默认流程', 'stages': [
                {'name': 'pending',   'progress': 0},
                {'name': 'sketch',    'progress': 20},
                {'name': 'lineart',   'progress': 40},
                {'name': 'detail',    'progress': 60},
                {'name': 'finish',    'progress': 80},
                {'name': 'completed', 'progress': 100},
            ]},
        ], ensure_ascii=False),
        # Spec19 VIP 折扣预设：JSON 数组（客户表单折扣输入 datalist 候选值，单位 %）
        'vip_discount_presets': json.dumps([95, 90, 88, 80]),
        'vip_discount_rounding': 'cent2',  # Spec 83：折扣取整默认档（订单级快照的建单默认值）
        # Spec20 日历订阅：默认关闭；token 留空（开启时由设置页生成，卡 86）
        'feed_enabled': '0',
        'feed_token': '',
        # Spec37 首页待收台账卡片：默认关闭（结款正常的用户不需要看，按需开启，D9）
        'payment_outstanding_card': '0',
    }
    for k, v in defaults.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v)
        )
    # 卡 168 T168.4：清残留（幂等）。M12/M13/M14 已经删过这四个键，此后任何残留
    # 都是历史版本的 `_ensure_default_settings` 复活出来的伪配置 —— 必须抹掉，
    # 否则 `apply_legacy_source_settings`（靠「键存在才应用」判定）会拿它回写
    # is_platform / default_fee_pct 列，实测把米画师的平台标记从 0 漂到 1。
    # ⚠️ 只在**迁移完成后**才敢删：未迁移库的这四个键是用户原序/平台勾选的唯一
    # 来源，迁移引擎后面还要读（M11/M12 搬列、M13/M14 删键由引擎自己负责）。
    if _enum_codes_migrated(conn):
        leftover = conn.execute(
            "SELECT COUNT(*) FROM settings WHERE key IN "
            "('source_list','platform_sources','payment_status_list','commission_type_list')"
        ).fetchone()[0]
        if leftover:
            conn.execute(
                "DELETE FROM settings WHERE key IN "
                "('source_list','platform_sources','payment_status_list','commission_type_list')")
            logger.info('卡168 T168.4: 清理 4 个遗留配置键 %d 行', leftover)


def _cleanup_legacy_palette_keys(conn) -> None:
    """卡 169 D-3：收口历史遗留的中文后缀 `cal_*` 配色键（幂等）。

    判据统一为「后缀能被解析成**另一个** code」（即后缀是标签或旧写法）。解析器按 kind
    分流，与 `models._normalize_enum_token` 同规：系统三类走 `enum_code`（认不出返回
    None），用户两类走 `resolve_choice_code`（读 choice_items，只读不建行）。解析不出
    code 的自定义阶段名（`cal_stage_草稿`）天然不受影响。
    命中后按 code 键是否已存在分两种处理：
      · `cal_<kind>_<code>` 已存在 ⇒ 中文键是旧版 `_ensure_default_settings` 复活出来
        的默认色残渣（留着会盖住用户配色，并被 save_color_preset 的整包快照带走）→ 删。
      · `cal_<kind>_<code>` 不存在 ⇒ 用户色只活在这一把中文键上 → **搬值过去再删**。
        M8-M10 对 source/commission_type 用的是 `seed_choice_items` 返回的**在用例**映射
        （`first_run=False` 时只含被订单用到的值），未被任何订单使用的内置标签不在其中、
        换键被跳过；此处若直接删就等于丢色（卡 169 真实库实测丢 6 个稿件类别色）。

    ⚠️ 调用点必须在 `init_db()` **末尾**：门控用的 `user_version=33` 由迁移引擎在本函数
    之外的后段才写入，放在中段会因门控为 False 整块跳过（卡 169 实测首启漏跑）。
    """
    _cal_kinds = {'cal_stage_': 'stage', 'cal_ddl_': 'ddl', 'cal_payment_': 'payment',
                  'cal_source_': 'source', 'cal_commission_': 'commission_type'}
    _sys_kinds = ('stage', 'ddl', 'payment')
    handled, moved = [], []
    for _key, _value in conn.execute(
            "SELECT key, value FROM settings WHERE key GLOB 'cal_*'").fetchall():
        for _prefix, _kind in _cal_kinds.items():
            if not _key.startswith(_prefix):
                continue
            _suffix = _key[len(_prefix):]
            _code = (enum_code(_kind, _suffix) if _kind in _sys_kinds
                     else resolve_choice_code(_kind, _suffix))
            if _code and _code != _suffix:
                _code_key = _prefix + _code
                if not conn.execute('SELECT 1 FROM settings WHERE key = ?',
                                    (_code_key,)).fetchone():
                    conn.execute('INSERT INTO settings (key, value) VALUES (?, ?)',
                                 (_code_key, _value))
                    moved.append(_code_key)
                conn.execute('DELETE FROM settings WHERE key = ?', (_key,))
                handled.append(_key)
            break
    if handled:
        logger.info('卡169 D-3: 收口中文后缀配色键 %d 个（其中搬值保色 %d 个: %s）: %s',
                    len(handled), len(moved), moved, handled)


# ═══════════════════════════════════════════════════════════
# 设置 CRUD
# ═══════════════════════════════════════════════════════════

def get_all_settings() -> dict:
    """获取所有设置，返回 {key: value}"""
    conn = get_db()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    return {r['key']: r['value'] for r in rows}


# Spec19 VIP 折扣预设兜底值（settings 缺失/损坏时使用）
DEFAULT_VIP_DISCOUNT_PRESETS = [95, 90, 88, 80]


def get_vip_discount_presets() -> list:
    """Spec19：VIP 折扣预设列表（每项 ∈ (0,100] 的数字）。
    settings 缺失/JSON 损坏/非法项全部剔除后为空时回退默认值。"""
    raw = get_all_settings().get('vip_discount_presets', '')
    try:
        vals = json.loads(raw) if raw else DEFAULT_VIP_DISCOUNT_PRESETS
    except (TypeError, ValueError):
        logging.warning('vip_discount_presets JSON 损坏，回退默认值: %r', raw)
        return list(DEFAULT_VIP_DISCOUNT_PRESETS)
    if not isinstance(vals, list):
        return list(DEFAULT_VIP_DISCOUNT_PRESETS)
    clean = []
    for v in vals:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if 0 < f <= 100:
            clean.append(int(f) if f == int(f) else f)
    return clean if clean else list(DEFAULT_VIP_DISCOUNT_PRESETS)


# Spec 83：折扣取整方式兜底值（settings 缺失/非法时使用）——与 services.finance 三档同名同义
DEFAULT_VIP_DISCOUNT_ROUNDING = 'cent2'
_VALID_DISCOUNT_ROUNDINGS = ('cent2', 'floor_yuan', 'round_yuan')
DISC_ROUNDING_LABELS = {
    'cent2': '不取整（保留两位小数）',
    'floor_yuan': '向下取整到元',
    'round_yuan': '四舍五入到元',
}


def get_vip_discount_rounding() -> str:
    """Spec 83：设置页「折扣取整方式（默认）」——建单时的默认取整档，非法回退 cent2。"""
    raw = get_all_settings().get('vip_discount_rounding', '')
    v = str(raw or '').strip()
    if v and v not in _VALID_DISCOUNT_ROUNDINGS:
        logging.warning('vip_discount_rounding 非法 %r，回退 %s', raw, DEFAULT_VIP_DISCOUNT_ROUNDING)
        return DEFAULT_VIP_DISCOUNT_ROUNDING
    return v or DEFAULT_VIP_DISCOUNT_ROUNDING


def get_detail_hidden_fields() -> set:
    """Spec 52（卡 238）：详情页**隐藏**字段 key 集合（settings.detail_hidden_fields，JSON 数组）。

    存「隐藏集」而非「显示集」：后续新增字段默认可见，配置陈旧也不会让新字段神秘消失。
    默认（键缺失）为**空集 = 全显示**，与历史行为逐位一致（零迁移）。

    兜底方向为「全显示」：JSON 损坏 / 类型错误时宁可多显示字段，也不可因解析失败而吞掉
    用户可见信息；但必须 `logging.warning` 显式留痕（禁静默降级）。
    """
    raw = get_all_settings().get('detail_hidden_fields', '')
    if not raw:
        return set()
    try:
        vals = json.loads(raw)
    except (TypeError, ValueError):
        logging.warning('detail_hidden_fields JSON 损坏，按全显示处理: %r', raw)
        return set()
    if not isinstance(vals, list):
        logging.warning('detail_hidden_fields 非数组，按全显示处理: %r', raw)
        return set()
    return {v for v in vals if isinstance(v, str)}


# ═══════════════════════════════════════════════════════════════════════════
# Spec 70（卡 310）：显示目录 _DISPLAY_FIELD_CATALOG —— 方案渲染的唯一真源
#
# 3 分区（accept/work/pay，最贴近用户心智）· 每个字段 {key, label, type, default_visible}：
#   - key 为方案 JSON 内字段键（与 §3.0 表一致）
#   - type 决定控件/渲染分派：text/select/date/ro/money/deposit/hours/block
#   - default_visible 默认是否显示（「存隐藏集」语义下 = 不在 hidden 即显示）
# 旧 `_DETAIL_FIELD_META`（basic/finance/schedule）+ `_DETAIL_SECTION_META`（6 区块）
# 由 app.py 的 `_LEGACY_DETAIL_TO_CATALOG` 映射到本目录（卡 311 迁移用）。
# ═══════════════════════════════════════════════════════════════════════════

DISPLAY_SECTIONS = [
    {'key': 'accept', 'name': '接单信息'},
    {'key': 'work', 'name': '制作与排期'},
    {'key': 'pay', 'name': '价格与收款'},
]

# 顺序即默认显示顺序（与卡 308 详情页三分区一致）；`project` 为 2026-12-18 复核补缺（O1）
DISPLAY_FIELD_CATALOG = {
    'accept': [
        {'key': 'project', 'label': '项目', 'type': 'text', 'default_visible': True},
        {'key': 'customer', 'label': '客户', 'type': 'select', 'default_visible': True},
        {'key': 'source', 'label': '来源', 'type': 'select', 'default_visible': True},
        {'key': 'category', 'label': '类别', 'type': 'select', 'default_visible': True},
        {'key': 'usage', 'label': '用途', 'type': 'select', 'default_visible': True},
        {'key': 'link', 'label': '原订单链接', 'type': 'text', 'default_visible': True},
        {'key': 'folder', 'label': '工作文件夹', 'type': 'text', 'default_visible': True},
        {'key': 'repeat', 'label': '复购', 'type': 'ro', 'default_visible': True},
    ],
    'work': [
        {'key': 'stage', 'label': '阶段', 'type': 'select', 'default_visible': True},
        {'key': 'ddl', 'label': 'DDL', 'type': 'select', 'default_visible': True},
        {'key': 'page', 'label': '页面截稿', 'type': 'date', 'default_visible': True},
        {'key': 'start', 'label': '排单开始', 'type': 'date', 'default_visible': True},
        {'key': 'days', 'label': '交付天数', 'type': 'ro', 'default_visible': True},
        {'key': 'end', 'label': '排单截止', 'type': 'date', 'default_visible': True},
        {'key': 'remain', 'label': '剩余天数', 'type': 'ro', 'default_visible': True},
        # Spec 91 D5=A：时薪/工时四 key 从 pay 迁到 work（与 _detail_body.html 工时子块同区）
        {'key': 'hourly', 'label': '单笔时薪', 'type': 'ro', 'default_visible': True},
        {'key': 'hours', 'label': '工时', 'type': 'hours', 'default_visible': True},
        {'key': 'deviation', 'label': '预估偏差', 'type': 'ro', 'default_visible': True},
        {'key': 'exclude', 'label': '时薪统计', 'type': 'check', 'default_visible': True},
        {'key': 'notes', 'label': '备注', 'type': 'block', 'default_visible': True},
        {'key': 'images', 'label': '作品图片', 'type': 'block', 'default_visible': True},
        # Spec 91 D4：定金模式「定金已收/尾款已收」双勾选（编辑页顶部状态条）纳入可配置
        {'key': 'dep_checks', 'label': '定金/尾款到账勾选', 'type': 'block', 'default_visible': True},
    ],
    'pay': [
        {'key': 'total', 'label': '总价', 'type': 'money', 'default_visible': True},
        {'key': 'deposit', 'label': '定金与尾款', 'type': 'deposit', 'default_visible': True},
        {'key': 'fee', 'label': '手续费', 'type': 'money', 'default_visible': True},
        # Spec 89：平台留档 / 线下私转（Spec 87 新增显示；条件：平台单且 platform_amount>0）
        {'key': 'platform_amount', 'label': '平台留档', 'type': 'money', 'default_visible': True},
        {'key': 'discount', 'label': '折扣', 'type': 'money', 'default_visible': True},
        {'key': 'net', 'label': '应收净额', 'type': 'ro', 'default_visible': True},
        {'key': 'status', 'label': '收款', 'type': 'select', 'default_visible': True},
        {'key': 'mode', 'label': '收款方式', 'type': 'select', 'default_visible': True},
        {'key': 'plans', 'label': '收款约定', 'type': 'block', 'default_visible': True},
        {'key': 'payments', 'label': '收款流水', 'type': 'block', 'default_visible': True},
        {'key': 'adjust', 'label': '费用调整', 'type': 'block', 'default_visible': True},
    ],
}

# 全部目录 key（有序）——方案 JSON 白名单与目录完整性校验用
DISPLAY_ALL_KEYS = [f['key'] for sec in ('accept', 'work', 'pay') for f in DISPLAY_FIELD_CATALOG[sec]]

# 复核补缺 4 key（O1 已入目录；其余 3 个为兜底/视图专属，不进目录勾选）：
#   created_at（创建时间，默认可见，不单独进勾选）
#   color（日历颜色，仅 edit 弹窗专属固定行）
#   days（已入目录 work.days，随 end 显隐）
DISPLAY_FALLBACK_KEYS = ('created_at',)
DISPLAY_VIEW_ONLY_KEYS = ('color',)

# 旧「详情页显示」键 → 目录 key（卡 311 迁移用；spec §3.3）
_LEGACY_DETAIL_TO_CATALOG = {
    'project_name': 'project', 'customer': 'customer', 'source': 'source',
    'commission_type': 'category', 'is_commercial': 'usage',
    'platform_url': 'link', 'work_folder': 'folder',
    'repeat': 'repeat',
    'current_stage': 'stage', 'stage_flow': 'stage',
    'ddl_status': 'ddl', 'page_deadline': 'page',
    'scheduled_start': 'start', 'scheduled_end': 'end', 'days_remaining': 'remain',
    'sec_notes': 'notes',
    'income': 'total', 'deposit': 'deposit', 'balance': 'deposit',
    'platform_fee': 'fee', 'discount': 'discount', 'discount_pct': 'discount',
    'actual_received': 'net', 'payment_status': 'status', 'payment_mode': 'mode',
    'hourly_rate': 'hourly', 'work_hours': 'hours', 'estimated_hours': 'hours',
    'hour_deviation': 'deviation', 'exclude_hourly': 'exclude',
    'sec_payment_plans': 'plans', 'sec_payments': 'payments',
    'sec_fee_adjustments': 'adjust', 'sec_gallery': 'images',
    'sec_stage_timeline': 'stage', 'notes': 'notes',
}

# ── Spec 70（卡 311）：display_schemes 数据模型（settings 键 JSON，D1）──────────
_DISPLAY_TARGETS = ('detail', 'edit', 'modal', 'quick')
_DISPLAY_SCHEMES_KEY = 'display_schemes'
_FULL_SCHEME_ID = 'full'
_SIMPLE_SCHEME_ID = 'simple'
_SIMPLE_VISIBLE = ['customer', 'ddl', 'remain', 'total', 'status', 'plans']


def _default_fields_order() -> dict:
    return {sec: [f['key'] for f in DISPLAY_FIELD_CATALOG[sec]] for sec in ('accept', 'work', 'pay')}


def _builtin_full_scheme(targets: list[str] | None = None) -> dict:
    return {
        'id': _FULL_SCHEME_ID,
        'name': '完整',
        'targets': list(targets or _DISPLAY_TARGETS),
        'sec_order': ['accept', 'work', 'pay'],
        'fields': _default_fields_order(),
        'hidden': [],
    }


def _builtin_simple_scheme() -> dict:
    return {
        'id': _SIMPLE_SCHEME_ID,
        'name': '简洁',
        'targets': list(_DISPLAY_TARGETS),
        'sec_order': ['accept', 'work', 'pay'],
        'fields': _default_fields_order(),
        'hidden': [k for k in DISPLAY_ALL_KEYS if k not in _SIMPLE_VISIBLE],
    }


def normalize_display_schemes(raw) -> dict | None:
    """把任意输入规整成合法 display_schemes dict；非法输入返回 None（调用方保留原值）。

    规则（§3.1 / §4.1）：
      - schemes 必须是非空 list；每项 id/name 非空字符串，targets ⊆ 四视图；
      - sec_order 必须是三分区的一个排列（缺/非法 → 默认顺序）；
      - fields[分区] 清洗为目录 key（未知丢弃、缺的补目录顺序）；
      - hidden 清洗为目录 key；**全隐藏（所有目录 key 都在 hidden）拒绝**（D8）；
      - defaults[target] 必须指向 targets 含该视图的方案（不合法 → 该视图回落 full/首方案）。
    """
    if not isinstance(raw, dict):
        return None
    schemes = raw.get('schemes')
    if not isinstance(schemes, list) or not schemes:
        return None
    clean = []
    seen_ids = set()
    for s in schemes:
        if not isinstance(s, dict):
            continue
        sid = str(s.get('id') or '').strip()
        name = str(s.get('name') or '').strip() or sid
        if not sid or sid in seen_ids:
            continue
        seen_ids.add(sid)
        targets = [t for t in (s.get('targets') or []) if t in _DISPLAY_TARGETS]
        sec_order = [k for k in (s.get('sec_order') or []) if k in ('accept', 'work', 'pay')]
        if len(sec_order) != 3 or len(set(sec_order)) != 3:
            sec_order = ['accept', 'work', 'pay']
        raw_fields = s.get('fields') if isinstance(s.get('fields'), dict) else {}
        fields = {}
        for sec in ('accept', 'work', 'pay'):
            catalog_keys = [f['key'] for f in DISPLAY_FIELD_CATALOG[sec]]
            want = raw_fields.get(sec) if isinstance(raw_fields.get(sec), list) else []
            seen = set()
            ordered = []
            for k in want:
                if k in catalog_keys and k not in seen:
                    seen.add(k)
                    ordered.append(k)
            for k in catalog_keys:
                if k not in seen:
                    ordered.append(k)
            fields[sec] = ordered
        hidden = [k for k in (s.get('hidden') or []) if k in DISPLAY_ALL_KEYS]
        # D8：全隐藏拒绝
        if len(set(hidden)) >= len(DISPLAY_ALL_KEYS):
            return None
        clean.append({
            'id': sid, 'name': name, 'targets': targets,
            'sec_order': sec_order, 'fields': fields,
            'hidden': sorted(set(hidden)),
        })
    if not clean:
        return None
    by_id = {s['id']: s for s in clean}
    defaults_raw = raw.get('defaults') if isinstance(raw.get('defaults'), dict) else {}
    defaults = {}
    for t in _DISPLAY_TARGETS:
        cand = defaults_raw.get(t)
        s = by_id.get(cand)
        if not s or (s['targets'] and t not in s['targets']):
            # 回落：优先 full 且含该视图；否则首个 targets 含该视图的方案；再否则首个
            s = by_id.get(_FULL_SCHEME_ID) if (by_id.get(_FULL_SCHEME_ID) and
                                              (not by_id[_FULL_SCHEME_ID]['targets'] or t in by_id[_FULL_SCHEME_ID]['targets'])) else None
            if not s:
                s = next((x for x in clean if not x['targets'] or t in x['targets']), clean[0])
        defaults[t] = s['id']
    return {'schemes': clean, 'defaults': defaults}


def _builtin_display_schemes() -> dict:
    return normalize_display_schemes({
        'schemes': [_builtin_full_scheme(), _builtin_simple_scheme()],
        'defaults': {t: _FULL_SCHEME_ID for t in _DISPLAY_TARGETS},
    })


def get_display_schemes() -> dict:
    """读取 display_schemes；未配置/损坏 → 内置「完整 + 简洁」。"""
    raw = get_all_settings().get(_DISPLAY_SCHEMES_KEY, '')
    if not raw:
        return _builtin_display_schemes()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        logging.warning('display_schemes JSON 损坏，回落内置方案: %r', raw[:200])
        return _builtin_display_schemes()
    norm = normalize_display_schemes(parsed)
    if norm is None:
        logging.warning('display_schemes 结构非法，回落内置方案')
        return _builtin_display_schemes()
    return norm


def save_display_schemes(data: dict) -> bool:
    """校验并保存 display_schemes（非法返回 False 不写入）。"""
    norm = normalize_display_schemes(data)
    if norm is None:
        return False
    update_settings({_DISPLAY_SCHEMES_KEY: json.dumps(norm, ensure_ascii=False)})
    return True


def ensure_display_schemes_migrated() -> bool:
    """Spec 70 §3.3（D3）：首读迁移——display_schemes 为空时由 detail_hidden_fields 生成详情默认方案。

    幂等：display_schemes 已存在即跳过返回 False；
    **无旧隐藏设置时不写库**（返回 False，读取侧走内置「完整」默认）——避免只读浏览
    详情/速览时向 settings 写入无关键（新库/开发库零写入）。有旧隐藏设置才迁移写库。
    """
    raw = get_all_settings().get(_DISPLAY_SCHEMES_KEY, '')
    if raw:
        return False
    legacy_hidden = get_detail_hidden_fields()
    if not legacy_hidden:
        return False
    fields = _default_fields_order()
    hidden = sorted({_LEGACY_DETAIL_TO_CATALOG[k] for k in legacy_hidden
                     if k in _LEGACY_DETAIL_TO_CATALOG})
    # 旧「详情页显示」隐藏集 → 建一个「详情页默认」方案（targets=[detail]）
    schemes = [
        {'id': 'detail-default', 'name': '详情页默认', 'targets': ['detail'],
         'sec_order': ['accept', 'work', 'pay'], 'fields': fields, 'hidden': hidden},
        _builtin_full_scheme(), _builtin_simple_scheme(),
    ]
    defaults = {t: _FULL_SCHEME_ID for t in _DISPLAY_TARGETS}
    defaults['detail'] = 'detail-default'
    norm = normalize_display_schemes({'schemes': schemes, 'defaults': defaults})
    if norm is None:
        return False
    update_settings({_DISPLAY_SCHEMES_KEY: json.dumps(norm, ensure_ascii=False)})
    return True


def resolve_display_scheme(target: str = 'detail') -> dict:
    """某视图目标的生效方案；target 非法 → detail。"""
    t = target if target in _DISPLAY_TARGETS else 'detail'
    data = get_display_schemes()
    sid = data['defaults'].get(t)
    for s in data['schemes']:
        if s['id'] == sid:
            return s
    return _builtin_full_scheme([t])


def legacy_hidden_aliases(hidden) -> set:
    """Spec 70 卡 317 兼容：目录 key 隐藏集 → 展开为模板使用的旧键集合。

    详情/速览模板历来用旧键判断（commission_type / platform_url / current_stage / sec_* 等）；
    方案按目录 key（category/usage/link/folder/stage/ddl/...）存隐藏。此函数把隐藏集里
    每个**目录 key** 反向展开成 `_LEGACY_DETAIL_TO_CATALOG` 中映射到它的全部旧键，并保留原 key。
    """
    hs = set(hidden or [])
    out = set(hs)
    for legacy, cat in _LEGACY_DETAIL_TO_CATALOG.items():
        if cat in hs:
            out.add(legacy)
    return out


def describe_display_scheme(target: str = 'detail') -> dict:
    """Spec 70 卡 312：给模板/路由用的显示描述。

    返回 {'hidden': set, 'sec_order': [accept,work,pay], 'target': target}；
    老库（display_schemes 键未写入）按旧行为：hidden=detail_hidden_fields、默认分区顺序。
    """
    t = target if target in _DISPLAY_TARGETS else 'detail'
    hidden = resolve_display_hidden(t)
    raw = get_all_settings().get(_DISPLAY_SCHEMES_KEY, '')
    if not raw:
        return {'hidden': hidden, 'sec_order': ['accept', 'work', 'pay'],
                'fields': _default_fields_order(), 'target': t}
    sc = resolve_display_scheme(t)
    sec_order = [k for k in (sc.get('sec_order') or []) if k in ('accept', 'work', 'pay')]
    if len(sec_order) != 3:
        sec_order = ['accept', 'work', 'pay']
    _f = sc.get('fields') if isinstance(sc.get('fields'), dict) and sc.get('fields') else _default_fields_order()
    return {'hidden': hidden, 'sec_order': sec_order, 'fields': _f, 'target': t}


def resolve_display_hidden(target: str = 'detail') -> set:
    """某视图的隐藏集；老库（display_schemes 键未写入）回落 detail_hidden_fields（D12）。

    观察期双源兼容（D12）：
      - display_schemes 键未写入（老库升级中间态）→ detail_hidden_fields；
      - display_schemes.detail 默认仍指向迁移自动生成的 `detail-default` → 以旧
        detail_hidden_fields 为准（旧设置页「详情页显示」保存的直接对象），保证
        旧卡片/旧测试写 detail_hidden_fields 后详情页立即生效；用户在方案面板
        显式切到其它方案后，再走方案隐藏集。
    """
    raw = get_all_settings().get(_DISPLAY_SCHEMES_KEY, '')
    if not raw:
        return get_detail_hidden_fields()
    data = get_display_schemes()
    if target == 'detail':
        sid = data['defaults'].get('detail')
        sc = next((s for s in data['schemes'] if s['id'] == sid), None)
        if sc is None:
            return get_detail_hidden_fields()
        legacy = get_detail_hidden_fields()
        if sc['id'] == 'detail-default':
            # 旧键存在（旧「详情页显示」保存/旧测试/升级中间态）→ 以旧键为准；
            # 旧键为空时再看方案（面板保存 full/simple/自建后 → 方案隐藏集）
            return legacy
        return set(sc.get('hidden') or [])
    return set(resolve_display_scheme(target).get('hidden') or [])


def update_settings(data: dict, conn=None) -> None:
    """批量更新设置；传入事务连接则不 commit（P19-F5：重命名+设置同事务）。"""
    own = conn is None
    if own:
        conn = get_db()
    for k, v in data.items():
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v)
        )
    if own:
        conn.commit()
        conn.close()
    # P19-F10：写设置后统一失效 choices 缓存（source_list/commission_type_list 等即时生效）
    _invalidate_choices_cache()


# ── Spec 27 task-117：统计实验室预设 CRUD（settings 表 JSON 数组存储）──

_STATS_LAB_PRESETS_KEY = 'stats_lab_presets'


def get_stats_lab_presets() -> list:
    """获取统计实验室预设列表。缺失 / JSON 损坏 → 返回 []。"""
    raw = get_all_settings().get(_STATS_LAB_PRESETS_KEY, '')
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return data
    except (ValueError, TypeError):
        pass
    return []


def _save_stats_lab_presets(presets: list) -> None:
    """保存预设列表（整体覆盖）。"""
    update_settings({_STATS_LAB_PRESETS_KEY: json.dumps(presets, ensure_ascii=False)})


def merge_commission_types(old_names: list, new_name: str) -> dict:
    """类别合并：把多个旧类别统一改判到目标类别（**全程 code 空间**）。

    卡 168 重写：入参 old_names 允许 code 或中文 label（前端在新建项未落库时只能给
    label），逐个归一为 code；new_name 是目标显示名 —— 已有同名项则并进它的 code，
    没有则当场登记新行。orders 列写 code，改名只动 choice_items.label。
    返回 {'merged': {入参: 单数}, 'total': int}。
    """
    if not old_names or not (new_name or '').strip():
        return {'merged': {}, 'total': 0}
    new_name = new_name.strip()
    merged = {}
    with transaction() as conn:
        ensure_choice_items_table(conn)
        target_code = (_ensure_choice_code_conn(conn, 'commission_type', new_name)
                       or new_name)
        old_codes = []
        for old in old_names:
            code = resolve_choice_code('commission_type', old.strip() if isinstance(old, str) else old)
            if code and code != target_code and code not in old_codes:
                old_codes.append(code)
        for old in old_codes:
            cnt = conn.execute(
                "UPDATE orders SET commission_type=?, updated_at=datetime('now','localtime') "
                "WHERE commission_type=?", (target_code, old)).rowcount
            if cnt > 0:
                merged[old] = cnt
        # 目标项改名（唯一事实源）+ 旧行删除（含颜色键，仅当无订单残留）
        row = conn.execute('SELECT label FROM choice_items WHERE kind=? AND code=?',
                           ('commission_type', target_code)).fetchone()
        if row and row[0] != new_name:
            conn.execute("UPDATE choice_items SET label=?, updated_at=datetime('now','localtime') "
                         'WHERE kind=? AND code=?', (new_name, 'commission_type', target_code))
        # Spec 28 迁移语义：目标无色而旧项有 → 继承第一个旧色（必须早于下面的删键）
        new_color_key = f'cal_commission_{target_code}'
        have_new = conn.execute('SELECT 1 FROM settings WHERE key=?',
                                (new_color_key,)).fetchone()
        if not have_new:
            for old in old_codes:
                old_color = conn.execute('SELECT value FROM settings WHERE key=?',
                                         (f'cal_commission_{old}',)).fetchone()
                if old_color:
                    conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)',
                                 (new_color_key, old_color[0]))
                    break
        # 旧行删除（含颜色键），仅当无订单残留
        for old in old_codes:
            left = conn.execute('SELECT COUNT(*) FROM orders WHERE commission_type=?',
                                (old,)).fetchone()[0]
            if left:
                logger.warning('类别合并：%s 仍有 %d 单残留，保留行', old, left)
                continue
            conn.execute('DELETE FROM choice_items WHERE kind=? AND code=?',
                         ('commission_type', old))
            conn.execute('DELETE FROM settings WHERE key=?', (f'cal_commission_{old}',))
    _invalidate_choices_cache()
    total = sum(merged.values())
    logger.info('类别合并：%s → 「%s」，共更新 %d 单', list(merged.keys()), new_name, total)
    return {'merged': merged, 'total': total}


def get_default_fee_for_source(source: str) -> float:
    """P19-F9：来源默认费率 %（choice_items.default_fee_pct 列，缺省 5.0，与订单表单默认值一致）；
    非平台来源/空来源 → 0.0（无手续费语义）。读已提交设置（自开连接），供写入管线使用。

    卡 169 D-2：入参兼容 code 与中文标签两种写法。写入管线给的是 code，而平台集合
    按 code 存 —— 直接拿 code 去比标签集会判成「非平台」，平台单费率恒为 0
    （实测 `bili` → 0.0 / `B站工坊` → 5.0，同样的钱一个扣费一个不扣）。
    """
    if not source:
        return 0.0
    code = resolve_choice_code('source', source) or source
    if code not in get_platform_source_codes():
        return 0.0
    for r in get_choice_rows('source'):            # Spec 33 卡 159：费率已列化
        if r['code'] == code:
            try:
                return float(r['default_fee_pct'])
            except (TypeError, ValueError):
                return 5.0
    try:
        return float(get_all_settings().get(f"default_fee_{choice_label('source', code)}", '5') or 5)
    except (TypeError, ValueError):
        return 5.0


def get_default_fees_map() -> dict:
    """#43：全部平台来源的默认费率映射 {source: pct}，供前端表单联动填充。
    非平台来源不入表（前端取不到 → 费率区隐藏/不填）。"""
    fees = {}
    try:
        settings = get_all_settings()
    except Exception as e:
        logging.error(f'get_default_fees_map 读取设置失败: {e}')
        settings = {}
    rows = {r['label']: r for r in get_choice_rows('source')}
    for src in get_platform_sources():
        r = rows.get(src)
        if r is not None:                          # Spec 33 卡 159：读列
            try:
                fees[src] = float(r['default_fee_pct'])
            except (TypeError, ValueError):
                fees[src] = 5.0
            continue
        try:
            fees[src] = float(settings.get(f'default_fee_{src}', '5') or 5)
        except (TypeError, ValueError):
            fees[src] = 5.0
    return fees


def resnapshot_fee_for_renamed_source(conn, order_ids: list, new_source: str) -> int:
    """P19-F9 来源重命名/合并级联：受影响订单 pct 快照刷新为新来源默认费率，
    并按快照重算 platform_fee / actual_received（income 不变），涉及客户统计同步重算。
    在传入事务连接上执行（与重命名/设置更新同事务，卡55 单管线）。
    只处理本次重命名实际波及的订单 id——原本就是新名称的订单不动（历史快照不改写）。

    卡 168：平台标记与费率改读 choice_items 列（platform_sources / default_fee_ 两族
    键已随 T168.4 删除）。`new_source` 传 code；兼容传 label（先归一）。
    """
    if not order_ids:
        return 0
    code = resolve_choice_code('source', new_source) or new_source
    row = conn.execute("SELECT is_platform, default_fee_pct FROM choice_items "
                       "WHERE kind='source' AND code=?", (code,)).fetchone()
    pct = 0.0
    if row and row['is_platform']:
        try:
            pct = float(row['default_fee_pct'] if row['default_fee_pct'] is not None else 5.0)
        except (TypeError, ValueError):
            pct = 5.0
    marks = ','.join('?' * len(order_ids))
    rows = conn.execute(
        f"SELECT id, customer_id, deposit, balance, discounted_income FROM orders WHERE id IN ({marks})",
        list(order_ids)
    ).fetchall()
    cids = set()
    for r in rows:
        income = float(r['deposit'] or 0) + float(r['balance'] or 0)
        # Spec19：费用按折后基数重算（D4 先折后费）；旧行 discounted_income 为 NULL 时兜底原价
        base = float(r['discounted_income']) if r['discounted_income'] is not None else income
        fee = round(base * pct / 100, 2) if pct > 0 else 0.0
        conn.execute(
            "UPDATE orders SET platform_fee_pct = ?, platform_fee = ?, actual_received = ?, "
            "updated_at = datetime('now','localtime') WHERE id = ?",
            (pct, fee, round(base - fee, 2), r['id'])
        )
        if r['customer_id']:
            cids.add(r['customer_id'])
    for cid in cids:
        recalc_customer_stats(cid, conn=conn)
    return len(rows)


# ── Spec 28 phase-14：来源合并后端（task-132；设置页 UI 归 task-133）──

def merge_sources(old_names: list, new_name: str) -> dict:
    """来源合并（D10：参考 merge_commission_types 同结构，不通用化）。

    卡 168 起**全程 code 空间**：old/new 先解析成 code（新名未登记则当场建行），
    orders.source 写目标 code。平台标记与默认费率从「settings 的 platform_sources /
    default_fee_* 键」改为读写 choice_items 的 is_platform / default_fee_pct 列
    （目标未标平台而任一旧名标了 → 继承；目标费率为默认 5.0 而旧名有非默认值 →
    继承第一个）；日历颜色键 cal_source_<code> 同理（目标无色继承第一个旧色）。
    随后删除旧行与旧色键，并对受影响订单重算费率快照
    （resnapshot_fee_for_renamed_source：按目标来源的默认费率重算 pct/fee/
    actual_received，客户统计同步刷新）。old == new_name 的项跳过。
    返回 {'merged': {旧显示名: count}, 'total': int}。
    """
    if not old_names or not (new_name or '').strip():
        return {'merged': {}, 'total': 0}
    new_name = new_name.strip()
    merged = {}
    with transaction() as conn:
        ensure_choice_items_table(conn)
        target_code = _ensure_choice_code_conn(conn, 'source', new_name) or new_name
        by_code = {r['code']: dict(r) for r in conn.execute(
            "SELECT code, label, is_platform, default_fee_pct FROM choice_items "
            "WHERE kind='source'").fetchall()}
        resolved = []
        for old in old_names:
            token = old.strip() if isinstance(old, str) else old
            code = resolve_choice_code('source', token) if token else None
            if code and code != target_code and code not in resolved:
                resolved.append(code)
        affected_ids: list = []
        for old_code in resolved:
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM orders WHERE source = ?", (old_code,)).fetchall()]
            cnt = conn.execute(
                "UPDATE orders SET source = ?, updated_at = datetime('now','localtime') WHERE source = ?",
                (target_code, old_code)
            ).rowcount
            if cnt > 0:
                label = (by_code.get(old_code) or {}).get('label', old_code)
                merged[label] = merged.get(label, 0) + cnt
                affected_ids.extend(ids)
        # 目标行：label 归一 + 平台/费率继承（目标缺省时）
        target_row = by_code.get(target_code)
        old_rows = [by_code[c] for c in resolved if c in by_code]
        if target_row is not None:
            sets, params = [], []
            if target_row['label'] != new_name:
                sets.append('label=?')
                params.append(new_name)
            if not target_row['is_platform'] and any(r['is_platform'] for r in old_rows):
                sets.append('is_platform=1')
            if float(target_row['default_fee_pct'] or 5.0) == 5.0:
                for r in old_rows:
                    fee = float(r['default_fee_pct'] or 5.0)
                    if fee != 5.0:
                        sets.append('default_fee_pct=?')
                        params.append(fee)
                        break
            if sets:
                sets.append("updated_at=datetime('now','localtime')")
                conn.execute(f"UPDATE choice_items SET {', '.join(sets)} "
                             'WHERE kind=? AND code=?', (*params, 'source', target_code))
        # 日历颜色：目标无色继承第一个旧色（必须早于删键）
        color_key = f'cal_source_{target_code}'
        if not conn.execute('SELECT 1 FROM settings WHERE key=?', (color_key,)).fetchone():
            for old_code in resolved:
                old_color = conn.execute('SELECT value FROM settings WHERE key=?',
                                         (f'cal_source_{old_code}',)).fetchone()
                if old_color:
                    conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)',
                                 (color_key, old_color[0]))
                    break
        # 旧行 + 旧色键删除（仅当无订单残留）
        for old_code in resolved:
            left = conn.execute('SELECT COUNT(*) FROM orders WHERE source = ?',
                                (old_code,)).fetchone()[0]
            if left:
                logger.warning('来源合并：%s 仍有 %d 单残留，保留行', old_code, left)
                continue
            conn.execute('DELETE FROM choice_items WHERE kind=? AND code=?', ('source', old_code))
            conn.execute('DELETE FROM settings WHERE key=?', (f'cal_source_{old_code}',))
        # 费率快照级联（同事务；平台标记已迁移，重算口径自洽）
        if affected_ids:
            resnapshot_fee_for_renamed_source(conn, affected_ids, target_code)
    _invalidate_choices_cache()
    total = sum(merged.values())
    # 卡 271：目标已存在（同名并入）时 target_existed=True，供前端区分「并入已有来源」
    target_label = (by_code.get(target_code) or {}).get('label') or new_name
    logger.info('来源合并：%s → 「%s」(code=%s, 已有=%s)，共更新 %d 单',
                list(merged.keys()), target_label, target_code, target_row is not None, total)
    return {'merged': merged, 'total': total, 'target_code': target_code,
            'target_label': target_label, 'target_existed': target_row is not None,
            # 卡 271：实际被合并的来源 code 列表——用于区分「没有可合并来源」与
            # 「来源已合并但暂无订单」（后者应算成功，不能报失败）
            'merged_codes': list(resolved)}


# 订单模板可复用字段白名单（P18-F3：排除日期与金额派生）
ORDER_TEMPLATE_FIELDS = (
    'customer_id', 'project_name', 'source', 'is_commercial',
    'commission_type', 'current_stage', 'payment_status', 'payment_mode',
    'platform_url', 'deposit', 'balance', 'platform_fee_pct', 'notes',
    'discount_pct',  # Spec19 订单级折扣快照（模板可携带折扣预填）
    'discount_rounding',  # Spec 83 折扣取整快照（模板可携带）
    'stage_flow',  # Spec12 阶段流程快照（模板可携带流程）
    'scheduled_start', 'scheduled_end', 'page_deadline',  # 排期字段
    'estimated_hours', 'work_hours', 'exclude_hourly',  # 工时字段
)


def _snapshot_template_data(form: dict) -> dict:
    """从表单提取可复用字段快照（仅保留白名单中非空值）。"""
    snap = {}
    for k in ORDER_TEMPLATE_FIELDS:
        v = form.get(k)
        if v is None:
            continue
        if isinstance(v, str) and v.strip() == '':
            continue
        snap[k] = v
    return snap


def create_order_template(name: str, data: dict) -> int:
    """保存订单模板：name + 可复用字段快照(JSON)。返回模板 ID。"""
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO order_templates (name, data_json) VALUES (?, ?)",
        (name, json.dumps(data, ensure_ascii=False))
    )
    tid = cur.lastrowid
    conn.commit()
    conn.close()
    return tid


def _parse_template_row(row) -> dict:
    d = dict(row)
    try:
        d['data'] = json.loads(d.get('data_json') or '{}')
    except Exception:
        d['data'] = {}
    return d


def list_order_templates() -> list[dict]:
    """模板列表（含解析后的 data），按创建时间倒序。"""
    conn = get_db()
    rows = conn.execute(
        "SELECT id, name, data_json, created_at FROM order_templates ORDER BY created_at DESC, id DESC"
    ).fetchall()
    conn.close()
    return [_parse_template_row(r) for r in rows]


def get_order_template(template_id: int) -> dict | None:
    conn = get_db()
    row = conn.execute(
        "SELECT id, name, data_json, created_at FROM order_templates WHERE id = ?",
        (template_id,)
    ).fetchone()
    conn.close()
    return _parse_template_row(row) if row else None


def delete_order_template(template_id: int) -> None:
    conn = get_db()
    conn.execute("DELETE FROM order_templates WHERE id = ?", (template_id,))
    conn.commit()
    conn.close()


def update_order_template(template_id: int, name: str, data: dict) -> None:
    """全量更新模板：名称 + 可复用字段快照(JSON)。"""
    conn = get_db()
    conn.execute(
        "UPDATE order_templates SET name = ?, data_json = ? WHERE id = ?",
        (name, json.dumps(data, ensure_ascii=False), template_id)
    )
    conn.commit()
    conn.close()


def get_source_list() -> list[str]:
    """所有来源显示名（按用户原序）。

    Spec 33 卡 159：数据源从 settings `source_list` 换成 choice_items 表，
    但**返回值仍是 label（中文显示名）** —— 值空间换码属卡 160/164，本卡零行为变化。
    """
    rows = get_choice_rows('source')
    if rows:
        return [r['label'] for r in rows]
    return [CODE_TO_LABEL['source'][c] for c in CODE_TO_LABEL['source']]


def get_platform_sources() -> set[str]:
    """平台来源显示名集合（choice_items.is_platform 列）。

    卡 159 仍返回 label 集合；`get_default_fee_for_source` 的「非平台 → 0.0」
    门控语义一字未改（实测库里 default_fee_ 对非平台来源也有惰性值，全靠这道门
    才没生效，门一撤就会给微信/QQ 单凭空加 5% 手续费）。
    """
    rows = get_choice_rows('source')
    if rows:
        return {r['label'] for r in rows if r['is_platform']}
    legacy = get_all_settings().get('platform_sources', '')
    plats = {x.strip() for x in legacy.split(',') if x.strip()}
    if not plats:
        logger.warning('get_platform_sources: choice_items 与 settings 均无平台来源，返回空集')
    return plats


def get_platform_source_codes() -> set[str]:
    """平台来源 code 集合 —— 模板做「本单来源是不是平台」判断专用。

    卡 169 D-2：`get_platform_sources()` 给的是**标签**（界面文案用），模板里却拿
    `order.source`（code）去比对，永远比不中 → 平台单渲染成「定金/尾款」块。
    code 空间判断必须用本函数。
    """
    rows = get_choice_rows('source')
    if rows:
        return {r['code'] for r in rows if r['is_platform']}
    # 表未播种时的兜底：get_choice_rows 走内置回退，其 is_platform 同样取自该常量
    return set(BUILTIN_PLATFORM_CODES)


def reset_settings() -> None:
    """重置所有设置为默认值"""
    conn = get_db()
    conn.execute("DELETE FROM settings")
    conn.commit()
    _ensure_default_settings(conn)
    conn.commit()
    conn.close()


# ═══════════════════════════════════════════════════════════
# 订单 CRUD
# ═══════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════
# 归档写入唯一入口（P19-F1）
# 约定：全库禁止裸写 is_archived=1 的 UPDATE 或字典赋值，
#       DB 直写一律经 set_archived()，管线字典一律经 _apply_archive_to_data()。
# completed_at / is_overdue 为事件快照：已归档单不回算（spec 11 §4）。
# ═══════════════════════════════════════════════════════════


def _calc_is_overdue_flag(scheduled_end, completed_at: str) -> int:
    """转发壳：实现见 services.archive.calc_is_overdue_flag（Spec 46 / A03-3）。"""
    return _archive.calc_is_overdue_flag(scheduled_end, completed_at)


def _apply_archive_to_data(data: dict, completed_at: str | None = None) -> dict:
    """管线字典级归档（唯一入口的内存形态）。

    completed_at 优先级：data 已有值（已归档单快照不回算）→ 参数（用户确认归属月）→ 今日。
    已归档单（data 已带 completed_at）的 is_overdue 同样保留快照不重算。
    """
    existing_completed = data.get('completed_at')
    final_completed = existing_completed or completed_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    data['is_archived'] = 1
    data['completed_at'] = final_completed
    if existing_completed:
        data['is_overdue'] = int(data.get('is_overdue') or 0)
    else:
        data['is_overdue'] = _archive.calc_is_overdue_flag(data.get('scheduled_end'), final_completed)
    return data


def set_archived(conn, order_id: int, archived: bool, completed_at: str | None = None, is_overdue: int | None = None) -> None:
    """归档写入唯一入口（DB 直写形态）。

    归档：completed_at 参数优先（用户确认归属月）→ 已有快照 → 今日；
         is_overdue 显式传入则用传入值（P15b/P18-F7 确认链），缺省按 scheduled_end 与 completed_at 比较。
    取消归档：completed_at / is_overdue 同步清空。
    """
    if archived:
        row = conn.execute(
            "SELECT scheduled_end, completed_at, is_overdue FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if row and row['completed_at'] and completed_at is None:
            # 已归档单：completed_at 快照不回算；is_overdue 缺省同样保留快照
            final_completed = row['completed_at']
            overdue_flag = int(row['is_overdue'] or 0) if is_overdue is None else (1 if is_overdue else 0)
        else:
            final_completed = completed_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            overdue_flag = (1 if is_overdue else 0) if is_overdue is not None \
                else _archive.calc_is_overdue_flag(row['scheduled_end'] if row else None, final_completed)
        conn.execute(
            "UPDATE orders SET is_archived = 1, completed_at = ?, is_overdue = ?, "
            "updated_at = datetime('now','localtime') WHERE id = ?",
            (final_completed, overdue_flag, order_id))
    else:
        conn.execute(
            "UPDATE orders SET is_archived = 0, completed_at = NULL, is_overdue = 0, "
            "updated_at = datetime('now','localtime') WHERE id = ?",
            (order_id,))


def _auto_calc_ddl_status(data: dict):
    """根据日期和阶段自动计算 DDL 状态 + 自动归档（动态选择）"""
    # 用模块级 date（非局部导入）：snapshot_stats 的冻结补丁作用于 db.date，
    # 局部导入会绕过冻结导致跨天对拍不确定（2026-10-14 修复）
    today = date.today()
    stage = data.get('current_stage', '')
    end_str = data.get('scheduled_end', '')
    payment = data.get('payment_status', '')

    paid = get_archive_paid_statuses()  # P19-F1：归档判定集合（含免收），与收入统计拆分

    # P19-F2：DDL/阶段取值改走元数据（取代 ddl[0..4]、stages[-2]/stages[-1] 位置魔法）
    ddl_normal = get_ddl_status('normal')
    ddl_due = get_ddl_status('due')
    ddl_overdue = get_ddl_status('overdue')
    ddl_done = get_ddl_status('done')
    ddl_cancelled = get_ddl_status('refund')
    stage_done = get_done_stage()
    stage_cancelled = get_refund_stage()

    # 完成 + 已结算/免收 → 自动归档（经唯一入口，写 completed_at/is_overdue）
    if stage == stage_done and payment in paid:
        data['ddl_status'] = ddl_done
        return _apply_archive_to_data(data)

    if stage == stage_done:
        data['ddl_status'] = ddl_done
        return data

    # 退单 + 已结算/免收 → 自动归档（免费退单不计入收入但需归档整理）
    if stage == stage_cancelled and payment in paid:
        data['ddl_status'] = ddl_cancelled
        return _apply_archive_to_data(data)

    if stage == stage_cancelled:
        data['ddl_status'] = ddl_cancelled
        return data

    if end_str and end_str.strip():
        try:
            # #40 P1：精确时间模式存的是 'YYYY-MM-DDTHH:MM'，取前 10 位统一按日期解析
            end_date = date.fromisoformat(end_str.strip()[:10])
            diff = (end_date - today).days
            if diff < 0:
                data['ddl_status'] = ddl_overdue
            elif diff <= 3:
                data['ddl_status'] = ddl_due
            else:
                data['ddl_status'] = ddl_normal
        except (ValueError, TypeError):
            logging.warning("_compute_ddl_status: 无法解析 scheduled_end=%r，ddl_status 回退正常", end_str)
            data['ddl_status'] = ddl_normal
    else:
        data['ddl_status'] = ddl_normal

    return data


# Spec 45（A03-1，D26）：金额计算唯一事实源已迁 services/finance.calc_financials
# （原 db.py:3983-4038 原样迁入，函数体规则逻辑零改动）。
# 三个只读依赖在下方注册后，本模块的 _calc_financials 仅为转发壳——
# db.py 内部 6 处调用点（create/update/merged/重算）零改动，继续走转发。
_finance.init(resolve_choice_code=resolve_choice_code,
              get_platform_source_codes=get_platform_source_codes,
              get_default_fee_for_source=get_default_fee_for_source,
              # Spec 57：平台手续费规则（计费基数 + 取整规则）
              get_fee_rule_for_source=get_fee_rule_for_source,
              # Spec 82：阶梯费率参数（画加 2026-08-29 新规）
              get_fee_tier_for_source=get_fee_tier_for_source)


def _calc_financials(data: dict, *, conn=None) -> dict:
    """金额计算转发壳（Spec 45）：唯一事实源在 services/finance.calc_financials。

    规则依据（Spec19 先折后费 D4 / P19-F9 费率快照 / Spec15 零费率语义 /
    #42 默认费率回填）见 services/finance.py 同名函数 docstring。

    Spec 48 阶段 1（卡 225）：`data` 含订单 `id` 时，自动取该单 **executed**
    费用调整注入公式合成应报总额；无 `id`（新建）或无调整记录时 adjustments
    为空 → **完全退化为既有路径**，存量订单与无调整新单逐位一致。
    6 处调用点无需改动。

    Spec 48 阶段 2（卡 226）：`conn` 为调用方事务连接时**必须透传** ——
    触点 f 在写事务内刚 INSERT/UPDATE 调整记录即重算，若另开连接读取会因
    未提交而读不到（SQLite 连接间不可见性），导致重算退化为无调整口径。
    """
    adjustments = None
    oid = data.get('id')
    if oid is not None:
        adjustments = get_fee_adjustments(int(oid), conn=conn,
                                          status=_finance.FEE_ADJ_EXECUTED)
    return _finance.calc_financials(data, adjustments=adjustments)


# P19-F8：写入时复购检测 _auto_detect_repeat 已删除（旧口径含退单且写入即腐烂，诊断 A3）。
# 复购标记改为查询时计算，见 _apply_repeat_for_rows（_refresh_ddl_for_rows 旁）；
# 落库两列暂留仅作旧版本回滚兜底，由 init_db 幂等回填维持新口径。


def _guard_born_settled_installment(data: dict) -> None:
    """Spec 49 / D11：新建分期单不得「出生即已结算」——无任何流水支撑必然违 INV-4。

    整单不拦（Spec 26 决策 4：整单不产生流水，收款状态手动管理）；
    0 元单豁免（净额 ≤ ε，INV-4 对 0 元单豁免）。
    拒绝抛 ValueError——create_order 返回 int 无 (ok, err) 通道，由路由层转 400
    （既有批量导入路径已有 try/except 兜底，不会 500）。
    调用时机：_calc_financials 之后（actual_received 已算）、INSERT 之前。
    """
    if (data.get('payment_mode') or 'simple') != 'installment':
        return
    if enum_code_or_raw('payment', data.get('payment_status')) != 'settled':
        return
    if float(data.get('actual_received') or 0) <= PAYMENT_EPSILON:
        return
    raise ValueError('未收齐不能置为已结算：新建分期单须先记收款流水'
                     '（整单收款请选「整单」模式，状态手动管理）')


def create_order(data: dict, conn=None, created_at: str | None = None) -> int:
    """创建订单，返回新 ID（P19-F5：财务→DDL/归档→插入→客户重算 单事务；
    P19-F8 起复购改查询时计算，不再写入落库）。

    Spec 53 卡 241：`conn` 由调用方提供时**复用其事务**（CSV 导入批处理逐行写入
    同一事务，任一行异常整体回滚）；不传则自开事务——既有全部调用方行为不变
    （`transaction()` 既有约定：业务函数通过 `conn=None` 参数复用事务连接）。

    Spec 68 卡 293：`created_at` 仅限关键字参数，缺省 None 时行为与现状完全一致
    （由 orders 表 `created_at` 列 DEFAULT `datetime('now','localtime')` 取值）；
    CSV 导入需保留文件创建时间时显式传入。
    """
    if conn is not None:
        return _create_order_with_conn(data, conn, created_at=created_at)
    with transaction() as c:
        order_id = _create_order_with_conn(data, c, created_at=created_at)
    # P19-F10：新订单可能带来 auto-discover 新值（手打来源/类别），失效缓存
    _invalidate_choices_cache()
    return order_id


def _create_order_with_conn(data: dict, conn, created_at: str | None = None) -> int:
    """create_order 的事务内实现（conn 必须已处于事务中）。"""
    _normalize_order_enum_fields(data, conn)  # Spec 56：用户枚举列先归一为 code
    data = _calc_financials(data, conn=conn)
    _guard_born_settled_installment(data)  # Spec 49 / D11：出生即结算拦截
    # 自动计算 DDL 状态 + 自动归档
    data = _auto_calc_ddl_status(data)
    columns = [
        'customer_id', 'project_name', 'source', 'is_commercial',
        'commission_type', 'current_stage', 'ddl_status',
        'deposit', 'balance', 'platform_fee', 'platform_fee_pct', 'platform_amount', 'income', 'actual_received',
        'discount_pct', 'discounted_income',  # Spec19 VIP 折扣（快照 + 折后落库）
        'discount_rounding',  # Spec 83：折扣取整方式（订单级快照，缺省 cent2）
        'payment_status', 'is_archived',
        'payment_mode',  # Spec 26：创建路径支持分期（阶段 3；D10 编辑白名单已在 task-107 登记）
        'notes', 'custom_color', 'platform_url', 'work_folder', 'page_deadline', 'scheduled_start', 'scheduled_end', 'sort_order',
        'completed_at', 'is_overdue',
        'estimated_hours', 'work_hours', 'exclude_hourly',  # P20b 时薪
        'stage_flow',  # Spec12 阶段流程快照
    ]
    # Spec 68 卡 293：显式传入创建时间时才写 created_at 列；缺省让 DB DEFAULT 生效
    _extra_cols: list[str] = []
    if created_at is not None:
        _extra_cols = ['created_at']
        data = {**data, 'created_at': created_at}
    columns = columns + _extra_cols
    nullable = {'customer_id', 'commission_type', 'notes', 'custom_color',
                'platform_url', 'work_folder', 'page_deadline', 'scheduled_start', 'scheduled_end', 'completed_at',
                'estimated_hours', 'work_hours', 'stage_flow',
                'discount_pct'}  # Spec19：NULL = 不打折（D2）
    # P19-F4 文本列缺省写列 DEFAULT/''，禁止写数字 0（修复幽灵值来源之一）
    text_defaults = {'project_name': '', 'source': 'mihuashi', 'current_stage': 'pending',
                     'ddl_status': 'normal', 'payment_status': 'unpaid',
                     'discount_rounding': DEFAULT_VIP_DISCOUNT_ROUNDING}  # Spec 83：缺省 cent2
    row = {}
    for k in columns:
        val = data.get(k)
        if val is None or val == '':
            if k in nullable:
                val = None
            elif k in text_defaults:
                val = text_defaults[k]
            else:
                val = 0
        row[k] = val
    row['is_commercial'] = int(row['is_commercial'] or 0)
    row['is_archived'] = int(row['is_archived'] or 0)
    row['is_overdue'] = int(row['is_overdue'] or 0)
    row['sort_order'] = int(row['sort_order'] or 0)

    placeholders = ', '.join(['?' for _ in columns])
    cols_str = ', '.join(columns)
    cur = conn.execute(f"INSERT INTO orders ({cols_str}) VALUES ({placeholders})",
                       [row[c] for c in columns])
    order_id = cur.lastrowid

    # 更新客户统计（同事务）
    if row['customer_id']:
        recalc_customer_stats(row['customer_id'], conn=conn)
    return order_id


def create_order_with_template(data: dict, template_name: str | None = None,
                               template_data: dict | None = None) -> int:
    """创建订单（可选同时保存模板）—— P19-F5 单事务：插入+recalc+模板入库 全成或全败。"""
    if not template_name:
        return create_order(data)
    with transaction() as conn:
        # 与 create_order 同管线，但复用同一事务连接
        _normalize_order_enum_fields(data, conn)  # Spec 56：用户枚举列先归一为 code
        data = _calc_financials(data, conn=conn)
        _guard_born_settled_installment(data)  # Spec 49 / D11：出生即结算拦截
        data = _auto_calc_ddl_status(data)
        columns = [
            'customer_id', 'project_name', 'source', 'is_commercial',
            'commission_type', 'current_stage', 'ddl_status',
            'deposit', 'balance', 'platform_fee', 'platform_fee_pct', 'platform_amount', 'income', 'actual_received',
            'discount_pct', 'discounted_income',  # Spec19 VIP 折扣（快照 + 折后落库）
            'discount_rounding',  # Spec 83：折扣取整方式（订单级快照，缺省 cent2）
            'payment_status', 'is_archived',
            'notes', 'custom_color', 'platform_url', 'work_folder', 'page_deadline', 'scheduled_start', 'scheduled_end', 'sort_order',
            'completed_at', 'is_overdue',
            'estimated_hours', 'work_hours', 'exclude_hourly',  # P20b 时薪
            'stage_flow',  # Spec12 阶段流程快照
        ]
        nullable = {'customer_id', 'commission_type', 'notes', 'custom_color',
                    'platform_url', 'work_folder', 'page_deadline', 'scheduled_start', 'scheduled_end', 'completed_at',
                    'estimated_hours', 'work_hours', 'stage_flow',
                    'discount_pct'}  # Spec19：NULL = 不打折（D2）
        text_defaults = {'project_name': '', 'source': 'mihuashi', 'current_stage': 'pending',
                         'ddl_status': 'normal', 'payment_status': 'unpaid'}
        row = {}
        for k in columns:
            val = data.get(k)
            if val is None or val == '':
                if k in nullable:
                    val = None
                elif k in text_defaults:
                    val = text_defaults[k]
                else:
                    val = 0
            row[k] = val
        row['is_commercial'] = int(row['is_commercial'] or 0)
        row['is_archived'] = int(row['is_archived'] or 0)
        row['is_overdue'] = int(row['is_overdue'] or 0)
        row['sort_order'] = int(row['sort_order'] or 0)
        placeholders = ', '.join(['?' for _ in columns])
        cols_str = ', '.join(columns)
        cur = conn.execute(f"INSERT INTO orders ({cols_str}) VALUES ({placeholders})",
                           [row[c] for c in columns])
        order_id = cur.lastrowid
        if row['customer_id']:
            recalc_customer_stats(row['customer_id'], conn=conn)
        # 模板快照同事务入库
        conn.execute(
            "INSERT INTO order_templates (name, data_json) VALUES (?, ?)",
            (template_name, json.dumps(template_data or {}, ensure_ascii=False))
        )
    # P19-F10：新订单可能带来 auto-discover 新值，失效缓存
    _invalidate_choices_cache()
    return order_id


def get_order(order_id: int, conn=None) -> dict | None:
    """获取单个订单；传入事务连接则复用（P19-F5）。复购标记查询时计算（P19-F8）。"""
    own = conn is None
    if own:
        conn = get_db()
    row = conn.execute(
        """SELECT o.*, c.name as customer_name
           FROM orders o
           LEFT JOIN customers c ON o.customer_id = c.id
           WHERE o.id = ?""",
        (order_id,)
    ).fetchone()
    result = _apply_repeat_for_rows([dict(row)], conn=conn)[0] if row else None
    if own:
        conn.close()
    return result


# update_order 金额/财务触发字段（P19-F5 单管线判定）
_MONEY_FIELDS = {'deposit', 'balance', 'platform_fee', 'platform_fee_pct', 'platform_amount', 'source', 'discount_pct', 'discount_rounding'}
_DDL_TRIGGER_FIELDS = {'current_stage', 'scheduled_end', 'payment_status'}


def _normalize_order_enum_fields(data: dict, conn) -> None:
    """Spec 56：建单/改单写路径对用户枚举列显式归一（中文/旧标签 → code），
    杜绝裸中文落 orders.source/commission_type/current_stage（D24）。

    在调用方事务内执行（conn 传入）：认得的值保留、认不出且非保留字分配 code；
    就地回写传入的 data 字典，无返回值。迁移期与读写两链共同收敛到 code 空间。
    注意：data 的键是**列名**，需经 COLUMN_TO_ENUM_KIND 映射为枚举 kind
    （如 current_stage → stage），再走 _ensure_choice_code_conn。
    """
    for column in ('source', 'commission_type', 'current_stage'):
        v = data.get(column)
        if isinstance(v, str) and v:
            kind = COLUMN_TO_ENUM_KIND.get(column, column)
            code = _ensure_choice_code_conn(conn, kind, v)
            if code is not None and code != v:
                data[column] = code


def update_order(order_id: int, data: dict, conn=None, *,
                 _auto_settle: bool = False) -> tuple:
    """更新订单（P19-F5 单管线 + 单事务）。返回 (True, '') / (False, 原因)。

    流程：读旧单 → merge → financials（金额/来源/客户变化时）
    → ddl/archive（阶段/日期/收款变化或财务已重算时，归档经 _auto_calc_ddl_status 唯一入口）
    → Spec 26 防错守卫（免收互斥 / D12① 金额冲突 / D12③ 切回拦截，拒绝即整单回滚）
    → 单次 UPDATE（D10 白名单含 payment_mode；D12③ 切分期自动生成初始收款）
    → 对 {新客户, 旧客户} 去重 recalc。全部在同一事务连接上。
    消除旧版 money 分支与 customer 分支的重复执行；修 A5（换客户旧客户不刷新）。
    P19-F8：repeat 环节移除，复购标记改查询时计算（_apply_repeat_for_rows），两列不再写入。
    Spec 26：conn= 复用外部事务（收款收齐自动结算在单事务内调用）；不传则自开，行为不变。
    Spec 49：_auto_settle=True 为**自动结算机械内部标记**（services/payment.py 的
    A5 收齐结算 / 统一重判经此传入）——其自身判据即 INV-4 检查（Σ ≥ 净额 − ε），
    D11 入口守卫对其豁免；守卫只拦「用户入口」（表单/路由手置 settled）。
    """
    if not data:
        return (False, '无变更字段')

    keys = set(data.keys())
    cust_changed = 'customer_id' in keys
    needs_financials = bool(_MONEY_FIELDS & keys) or cust_changed
    needs_ddl = bool(_DDL_TRIGGER_FIELDS & keys) or needs_financials

    own = conn is None
    with (transaction() if own else nullcontext(conn)) as conn:
        existing = get_order(order_id, conn=conn)
        if not existing:
            return (False, '订单不存在')
        old_cid = existing.get('customer_id')

        _normalize_order_enum_fields(data, conn)  # Spec 56：用户枚举列先归一为 code
        merged = {**existing, **data}
        if needs_financials:
            # P19-F9 快照规则：显式提交 platform_fee_pct → 用之并随单落库；
            # 切换来源且合并后 pct 为 None（未指定）→ 按新来源默认费率刷新快照；
            # 否则 → merged 继承 existing 快照原样保留（未显式变更不改写）。
            # #40 P3：编辑路由总会传 platform_fee_pct 键（留空为 None），
            # 改用值判断而非键存在性，修复切回平台来源默认费率不生效。
            if 'source' in keys and merged.get('platform_fee_pct') is None:
                merged['platform_fee_pct'] = get_default_fee_for_source(merged.get('source') or '')
            merged = _calc_financials(merged, conn=conn)
        if needs_ddl:
            # DDL 重算 + 「终态+已结算/免收」自动归档（内部经 _apply_archive_to_data）
            merged = _auto_calc_ddl_status(merged)

        # ── Spec 26 防错守卫（拒绝 = 整单事务回滚，路由层按 (ok, err) 转提示）──
        target_mode = merged.get('payment_mode') or 'simple'
        mode_switch = ('payment_mode' in keys
                       and (data.get('payment_mode') or 'simple')
                       != (existing.get('payment_mode') or 'simple'))
        if mode_switch and target_mode == 'simple':
            # D12③：installment→simple 有收款记录 → 拒绝（先清空再切）
            cnt = conn.execute(
                "SELECT COUNT(*) FROM order_payments WHERE order_id = ?", (order_id,)
            ).fetchone()[0]
            if cnt:
                return (False, f'本单已有 {cnt} 笔收款记录，清空后才能切回整单收款')
        if target_mode == 'installment':
            # 免收互斥（spec §3.2：免收走 simple 归档语义；覆盖切向与置免收双向组合）
            if enum_code_or_raw('payment', merged.get('payment_status')) == 'waived':
                return (False, '免收订单与分期收款互斥（免收按整单归档语义处理）')
            # D12①：金额改小 → 重算后净额不得低于已到账（容差 0.01）
            if needs_financials:
                received = get_received_amount(order_id, conn=conn)
                new_net = float(merged.get('actual_received') or 0)
                if received > 0 and new_net < received - PAYMENT_EPSILON:
                    return (False, f'应收净额 {new_net:.2f} 已低于已到账 {received:.2f}，'
                                   '请先核减收款记录再修改金额')
            # Spec 49 / D11：未收齐不能置「已结算」——结算须以真实流水为据。
            # 转换语义：仅拦截「本次更新把状态置为 settled」的动作（入口拦截）；
            # 存量「已结算但未收齐」脏单的普通编辑放行（表单总回传当前值，按状态拦截
            # 会阻塞存量单编辑且无法自愈），存量留 INV 巡检 + 发布前 D25 复核。
            # 豁免：① simple→installment 切换（D12③ 同事务自动生成初始收款，写完即收齐）；
            # ② _auto_settle 自动结算机械（A5/重判自身判据即 INV-4，非用户入口）。
            # 判据同源 INV-4（分期 settled ⟺ Σ ≥ 净额 − ε；0 元单天然豁免）。
            setting_settled = ('payment_status' in keys
                               and enum_code_or_raw('payment', data.get('payment_status')) == 'settled'
                               and enum_code_or_raw('payment', existing.get('payment_status')) != 'settled')
            if (setting_settled and not _auto_settle
                    and not (mode_switch and target_mode == 'installment')):
                received = get_received_amount(order_id, conn=conn)
                new_net = float(merged.get('actual_received') or 0)
                if received < new_net - PAYMENT_EPSILON:
                    return (False, f'未收齐不能置为已结算：已到账 {received:.2f} / '
                                   f'应收净额 {new_net:.2f}，请先在订单详情页录入收款流水')

        merged['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        # 过滤掉非 orders 表的列（如 JOIN 带来的 customer_name、查询时计算的 repeat 两列）
        order_columns = {
            'id', 'customer_id', 'project_name', 'source', 'is_commercial',
            'commission_type', 'current_stage', 'ddl_status',
            'deposit', 'balance', 'platform_fee', 'platform_fee_pct', 'platform_amount', 'income', 'actual_received',
            'discount_pct', 'discounted_income',  # Spec19 VIP 折扣（快照 + 折后落库）
            'discount_rounding',  # Spec 83：折扣取整方式（订单级快照，缺省 cent2）
            'payment_status', 'is_archived',
            'payment_mode',  # Spec 26 D10：收款模式白名单登记（保持性：切换保存后重开不丢）
            'notes', 'custom_color', 'platform_url', 'work_folder', 'page_deadline', 'scheduled_start', 'scheduled_end',
            'image_url', 'image_path', 'has_image',
            'completed_at', 'is_overdue',
            'estimated_hours', 'work_hours', 'exclude_hourly',  # P20b 时薪三列（不进 _MONEY_FIELDS，不触发财务重算）
            'stage_flow',  # Spec12 阶段流程快照
            'sort_order', 'created_at', 'updated_at'
        }
        # 未触发任何管线时仅写传入字段（部分更新语义保留）；触发过管线则写全 merged
        payload = {k: v for k, v in merged.items() if k in order_columns} \
            if (needs_financials or needs_ddl) else {k: v for k, v in data.items() if k in order_columns}
        payload['updated_at'] = merged['updated_at']
        payload.pop('id', None)

        set_clause = ', '.join([f"{k} = ?" for k in payload.keys()])
        conn.execute(f"UPDATE orders SET {set_clause} WHERE id = ?",
                     list(payload.values()) + [order_id])

        # D12③：simple→installment 且已收齐 → 同事务自动生成 1 笔初始收款
        # （保数字连续性：否则已结算单切分期后已到账瞬间归零）；paid_at 取
        # 有效排期日，无/非法排期退今日；0 元已结算单无款可搬，跳过并留痕。
        if (mode_switch and target_mode == 'installment'
                and merged.get('payment_status') in get_paid_statuses()):
            amount = round(float(merged.get('actual_received') or 0), 2)
            if amount > 0:
                d = _safe_iso(merged.get('scheduled_end'))
                paid_at = d.isoformat() if d else date.today().isoformat()
                conn.execute(
                    "INSERT INTO order_payments (order_id, paid_at, amount, note) "
                    "VALUES (?, ?, ?, ?)",
                    (order_id, paid_at, amount, '切换分期自动生成（原整单已结算）'))
                logger.info('Spec26 D12③ 订单 %s 切分期：自动生成初始收款 %s ¥%.2f',
                            order_id, paid_at, amount)

        # Spec 72 阶段 0（卡 330）：分期单手选「已收定金」→ 自动补「定金」约定 + 到账流水。
        # 仅用户入口（非 _auto_settle）、目标状态 deposit_paid、且当前 Σ流水 == 0 时生效：
        # 手选状态必须落成真实流水，否则后续任何金额编辑的 retalc 会把手选改回去。
        if (not _auto_settle and target_mode == 'installment'
                and 'payment_status' in keys
                and enum_code_or_raw('payment', merged.get('payment_status')) == 'deposit_paid'
                and not mode_switch):
            try:
                _ensure_deposit_paid_data(order_id, conn)
            except Exception as e:   # 补数据失败不阻断主保存（留痕日志）
                logger.warning('Spec72 订单 %s 手选已收定金自动补数据失败: %s', order_id, e)

        # Spec 74 阶段 0（卡 345）：整单（simple）已结算 ↔ 流水闭环。
        # ① 取消结清（existing settled → 非 settled）：回收自动补的流水（只删 note 匹配行）；
        # ② 置为已结算（最终状态 settled，含「存量已结清单重新保存自愈」）：补一条差额流水
        #    （幂等；已有自动流水/已足额不重复补）→ Σ流水 == 应收净额 → 待收 0。
        # 仅用户入口（非 _auto_settle）、非切模式（mode_switch）、整单模式才触发。
        if (not _auto_settle and not mode_switch and target_mode == 'simple'
                and 'payment_status' in keys):
            old_ps = enum_code_or_raw('payment', existing.get('payment_status'))
            new_ps = enum_code_or_raw('payment', merged.get('payment_status'))
            try:
                if old_ps == 'settled' and new_ps != 'settled':
                    _remove_simple_settled_autopay(order_id, conn)
                elif new_ps == 'settled':
                    _ensure_simple_settled_data(order_id, conn)
            except Exception as e:   # 补/删流水失败不阻断主保存（留痕日志）
                logger.warning('Spec74 订单 %s 整单已结算流水联动失败: %s', order_id, e)

        # Spec 75 阶段 0（卡 349）：整单已结算后改价 → 自动流水对齐净额（涨补/跌减/归零删）。
        # 判据：净额真的变了（重算后 new ≠ old），不是看 data 有没有金额键；
        # 仅用户入口、非切模式、整单、最终状态仍为 settled 时触发（与手选状态切换互斥）。
        if (not _auto_settle and not mode_switch and target_mode == 'simple'
                and needs_financials):
            new_net = round(float(merged.get('actual_received') or 0), 2)
            old_net = round(float(existing.get('actual_received') or 0), 2)
            if (abs(new_net - old_net) > PAYMENT_EPSILON
                    and enum_code_or_raw('payment', merged.get('payment_status')) == 'settled'):
                try:
                    _ensure_simple_settled_data(order_id, conn)
                    _sync_simple_settled_autopay(order_id, conn)
                except Exception as e:
                    logger.warning('Spec75 订单 %s 整单已结算改价流水同步失败: %s', order_id, e)

        # Spec 41 触点 d：收款模式切换后统一重判（卡 204 副本实测修正：必须位于
        # D12③ 之后——simple→installment 时初始收款是重判的输入，先重判会把已结算单
        # 错翻为 unpaid 再补生成全额流水，留下 INV-4 违例； installment→simple 由
        # _recalc_payment_state 的模式守卫天然跳过）
        if mode_switch:
            _payment.recalc_payment_state(order_id, conn)

        # Spec 41 触点 c：金额字段变更后统一重判收款状态
        # （重判内部只写 payment_status，不再触发金额管线，故不会递归）
        if needs_financials:
            _payment.recalc_payment_state(order_id, conn)

        # Spec 77 卡 A：改价 / 改折扣 / 改手续费后，重算「费用调整并入约定」的差额。
        # 原实现只在费用调整增删改执行时触发（触点 f），改价路径漏调 → 按折后金额算的
        # 整单折扣并入额（_fee_adj_plan_sync_target = −round(折后 × rate, 2)）不会随新价变，
        # 订正为幂等重放（差额 0 时 no-op，无费用调整时也是空操作）。
        if needs_financials and not mode_switch:
            try:
                _recalc_payment_state_fee_adjustment(order_id, conn)
            except Exception as e:   # 不阻断主保存
                logger.warning('Spec77 订单 %s 改价后费用调整并入重算失败: %s', order_id, e)

        # 客户统计：新旧客户集去重 recalc（修 A5：换客户旧客户也要刷新）
        new_cid = payload.get('customer_id', old_cid)
        for cid in {old_cid, new_cid}:
            if cid:
                recalc_customer_stats(cid, conn=conn)

    # P19-F10：订单更新可能带来 auto-discover 新值，失效缓存
    _invalidate_choices_cache()
    return (True, '')


def _derived_fields(data: dict, bump_updated_at: bool = True) -> dict:
    """派生字段唯一实现（Spec 41 A2 收敛）。

    单条重算（`recompute_order`）与批量重算（`batch_recompute_orders`）共用本函数，
    杜绝两处字段集漂移（历史上批量版本漏写 `discounted_income`，破坏 INV-1）。

    Args:
        data: 经 `_calc_financials` + `_auto_calc_ddl_status` 管线处理后的订单字典。
        bump_updated_at: 是否把 `updated_at` 刷成当前时间。用户主动重算 = True（等同一次编辑）；
            **升级路径的数据重算层 = False（Spec 43 D11）**——升级不是用户编辑，
            不得把全部订单的「最后修改时间」刷成同一时刻（会把列表排序打乱）。

    Returns:
        仅含派生字段的字典；归档判定为真时附带 `is_archived` / `completed_at` / `is_overdue`。
    """
    derived = {
        'ddl_status': data.get('ddl_status'),
        'income': float(data.get('income') or 0),
        'discounted_income': float(data.get('discounted_income') or 0),  # Spec19：折后随财务管线重算
        'platform_fee': float(data.get('platform_fee') or 0),
        'actual_received': float(data.get('actual_received') or 0),
    }
    if bump_updated_at:
        derived['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    # 归档非破坏性：仅在算法判定为归档时置 1，从不取消现有归档；
    # completed_at/is_overdue 经管线唯一入口（已归档单保留快照，缺失才回填）
    if int(data.get('is_archived') or 0) == 1:
        derived['is_archived'] = 1
        derived['completed_at'] = data.get('completed_at')
        derived['is_overdue'] = int(data.get('is_overdue') or 0)
    return derived


def recompute_order(order_id: int, bump_updated_at: bool = True) -> bool:
    """P17a 按现有字段用最新算法重算并保存派生状态。

    场景：历史订单按录入当时算法落库，阶段算法演进后出现不一致
    （应归档未归档、应逾期未标）。本函数取订单现有字段重跑
    `_calc_financials` → `_auto_calc_ddl_status`
    管线，只回写派生字段（财务/DDL/归档），
    **不改用户手填内容**（阶段、金额、日期、来源等原样保留）。
    归档沿用非破坏性约定（只置 1 从不置 0）。
    P19-F5：读+重算+写+recalc 收拢为单事务。
    P19-F8：复购不再回写（查询时计算，_apply_repeat_for_rows）。
    """
    with transaction() as conn:
        existing = get_order(order_id, conn=conn)
        if not existing:
            return False

        # 以现有字段为输入重跑管线（P19-F9：platform_fee_pct 快照随单落库，手续费按订单自身快照重算）
        data = dict(existing)
        data = _calc_financials(data, conn=conn)
        data = _auto_calc_ddl_status(data)

        # 只回写派生字段，用户手填内容保持不变
        # Spec 41 A2：派生字段改由 _derived_fields 唯一实现（与批量重算同源）
        derived = _derived_fields(data, bump_updated_at=bump_updated_at)

        set_clause = ', '.join([f"{k} = ?" for k in derived.keys()])
        conn.execute(f"UPDATE orders SET {set_clause} WHERE id = ?",
                     list(derived.values()) + [order_id])
        # Spec 41 触点 e：重算后统一重判收款状态（净额变化可能改变收齐判定）
        _payment.recalc_payment_state(order_id, conn)
        if existing.get('customer_id'):
            recalc_customer_stats(existing['customer_id'], conn=conn)
    return True


def delete_order(order_id: int, reason: str = '') -> bool:
    """Spec 58：软删除订单 —— 只打标记进入回收站，不再物理删除。

    口径见 spec-58 §3：删除 = 该单算错或多算，故标记后即从全部业务出口隐藏，
    且**不计入**客户历史收入（此处触发 `recalc_customer_stats` 重算）。
    关联数据（流水 / 计划 / 费用调整 / 改期 / 图片）随订单隐藏，物理清理只在
    `purge_order`（彻底删除，阶段 3）发生。

    `reason` 为可选删除原因（留空记 NULL）。返回 False = 订单不存在或已在回收站。
    """
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id, commission_type, current_stage, source FROM orders "
            "WHERE id = ? AND " + alive_orders_sql(),
            (order_id,)
        ).fetchone()
        if not row:
            return False
        conn.execute(
            "UPDATE orders SET deleted_at = datetime('now','localtime'), "
            "delete_reason = ?, updated_at = datetime('now','localtime') WHERE id = ?",
            (reason or None, order_id))
        if row and row['customer_id']:
            recalc_customer_stats(row['customer_id'], conn=conn)
        # 自动清理：检查类别/阶段/来源是否还有订单使用，无则移除对应颜色配置
        _cleanup_unused_color_settings(conn, row)
    return True


def _cleanup_unused_color_settings(conn, deleted_row) -> None:
    """删除订单后检查三个字段（commission_type/current_stage/source），
    如果某值不再被任何订单使用，则从 settings 表移除对应 cal_* 颜色配置。
    """
    if not deleted_row:
        return
    # (字段名, 颜色前缀, 是否允许清理)
    checks = [
        ('commission_type', 'cal_commission_', True),
        ('current_stage', 'cal_stage_', True),
        ('source', 'cal_source_', True),
    ]
    for field, prefix, _ in checks:
        value = deleted_row[field]
        if not value:
            continue
        still_used = conn.execute(
            f"SELECT COUNT(*) FROM orders WHERE {field} = ?",
            (value,)
        ).fetchone()[0]
        if still_used == 0:
            color_key = f'{prefix}{value}'
            conn.execute("DELETE FROM settings WHERE key = ?", (color_key,))
            logger.info('字段 %s 值「%s」已无订单使用，自动清理颜色配置 %s', field, value, color_key)


# ── Spec 26 分期收款流水（order_payments CRUD + 收齐自动结算，路由归 task-108）──

def _reorder_rows(table: str, order_id: int, ids: list, conn=None) -> tuple:
    """Spec 79：按给定 id 顺序重写某表本单行的 sort_order（1..N，幂等）。

    校验：ids 必须是本单该表「全部行」的 id 集合（乱序/缺漏/夹带别单 id 均拒绝），
    避免前端部分提交把未列出的行挤到后面或污染。
    返回 (ok, msg)。
    """
    if not isinstance(ids, list) or not ids:
        return (False, '排序数据为空')
    try:
        ids = [int(x) for x in ids]
    except (TypeError, ValueError):
        return (False, '排序数据无效')
    if len(set(ids)) != len(ids):
        return (False, '排序数据有重复')
    c, close = _metric_conn(conn)
    try:
        rows = c.execute(f"SELECT id FROM {table} WHERE order_id = ?", (order_id,)).fetchall()
        own_ids = {r[0] for r in rows}
        if set(ids) != own_ids:
            return (False, '排序数据与本单约定/流水/调整不一致，请刷新后重试')
        for i, _id in enumerate(ids, 1):
            c.execute(f"UPDATE {table} SET sort_order = ? WHERE id = ? AND order_id = ?",
                      (i, _id, order_id))
        if close:
            c.commit()
        return (True, '已保存顺序')
    finally:
        if close:
            c.close()


def reorder_plans(order_id: int, ids: list, conn=None) -> tuple:
    """Spec 79：拖动排序 —— 收款约定。"""
    return _reorder_rows('order_payment_plans', order_id, ids, conn)


def reorder_payments(order_id: int, ids: list, conn=None) -> tuple:
    """Spec 79：拖动排序 —— 收款流水。"""
    return _reorder_rows('order_payments', order_id, ids, conn)


def reorder_fee_adjustments(order_id: int, ids: list, conn=None) -> tuple:
    """Spec 79：拖动排序 —— 费用调整。"""
    return _reorder_rows('order_fee_adjustments', order_id, ids, conn)


def list_payments(order_id: int, conn=None) -> list[dict]:
    """收款流水列表（到账日升序，同日按录入顺序）。"""
    c, close = _metric_conn(conn)
    rows = c.execute(
        "SELECT id, order_id, paid_at, amount, note, created_at, sort_order "
        "FROM order_payments WHERE order_id = ? "
        "ORDER BY CASE WHEN sort_order IS NULL THEN 1 ELSE 0 END, sort_order ASC, paid_at ASC, id ASC",
        (order_id,)
    ).fetchall()
    if close:
        c.close()
    return [dict(r) for r in rows]


def get_received_amount(order_id: int, conn=None) -> float:
    """已到账合计（Σ笔，round 2；详情页待收 = actual_received − 本值）。"""
    c, close = _metric_conn(conn)
    row = c.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM order_payments WHERE order_id = ?",
        (order_id,)
    ).fetchone()
    if close:
        c.close()
    return round(row[0], 2)


def _payment_write_ctx(conn):
    """内部：收款写操作事务上下文 —— 传入连接则复用（不 commit/close），否则自开。"""
    return nullcontext(conn) if conn is not None else transaction()


def recalc_order_financials(order_id: int, conn=None) -> bool:
    """费用调整变更后重算订单金额并落库（Spec 48 阶段 2，供触点 f 调用）。

    经 `_calc_financials` **唯一公式入口**重算（该函数会自动注入本单 executed 调整），
    写回 `income` / `discounted_income`（应报总额位，见阶段 1 INV-1 说明）/
    `platform_fee` / `platform_fee_pct` / `actual_received`。

    与 `update_order` 的区别：本函数**只写金额列**，不走 DDL/归档/客户统计管线 ——
    调用方（触点 f）已在事务内，且金额重算不应触发那些副作用。

    `conn` 为调用方事务连接（透传以保证可见本事务未提交的调整记录，见
    `_calc_financials` 说明）；为 None 时自开事务（同 `_fee_adj_write_ctx` 约定），
    避免裸 AttributeError。
    """
    with _payment_write_ctx(conn) as c:
        # Spec 58：已删订单不参与财务重算（口径 1：删除 = 该单不计入）
        row = c.execute(f"SELECT * FROM orders WHERE id = ? AND {alive_orders_sql()}",
                        (order_id,)).fetchone()
        if not row:
            return False
        data = _calc_financials(dict(row), conn=c)
        c.execute(
            """UPDATE orders SET income = ?, discounted_income = ?, platform_fee = ?,
               platform_fee_pct = ?, actual_received = ?,
               updated_at = datetime('now','localtime') WHERE id = ?""",
            (data.get('income'), data.get('discounted_income'), data.get('platform_fee'),
             data.get('platform_fee_pct'), data.get('actual_received'), order_id))
        return True


# Spec 46：收款服务抽取（A03-2）—— 实现迁 services/payment.py，本处仅注册依赖 + 转发壳。
# 常量 NO_AUTO_SETTLE_STATUSES 单一事实源在 services/payment.py；PAYMENT_EPSILON 在 db 常量区。
_payment.init(
    get_order=get_order,
    update_order=update_order,
    get_received_amount=get_received_amount,
    enum_code_or_raw=enum_code_or_raw,
    payment_epsilon=PAYMENT_EPSILON,
    # Spec 48 阶段 2：触点 f 需要「金额重算」能力（依赖 _calc_financials，故留在 db 侧注入）
    recalc_order_financials=recalc_order_financials,
)
# Spec 46：归档/逾期服务抽取（A03-3）—— 依赖经 init 注入（依赖单向 db → services）。
_archive.init(enum_code_or_raw=enum_code_or_raw)


def _settle_if_received_full(order: dict, received: float, conn) -> bool:
    """转发壳：实现见 services.payment.settle_if_received_full（Spec 46 / A03-2）。"""
    return _payment.settle_if_received_full(order, received, conn)


def _recalc_payment_state_fee_adjustment(order_id: int, conn) -> bool:
    """转发壳：实现见 services.payment.recalc_payment_state_fee_adjustment（Spec 46 预留 / Spec 48 阶段 2 接入）。

    返回**金额重算是否成功**（订单不存在 → False）；「无需改写状态」属幂等成功态，
    不因而返回 False。

    补同步（G2-② 差额并入的「重算时幂等重放」）：服务层重算成功后再把本单**已执行 ×
    加钱 × 定额**的调整逐条对 `_sync_adjustment_plan_append` 重放一次（幂等：只施加
    target − 已并入额，不叠加）。覆盖「调整执行时订单还没有 pending 约定」导致并入
    被跳过、后来才建出约定的场景（如先加价后点「对齐到定金/尾款」）：下次重算即补上
    差额，差额不再只能靠 plans_gap 提示。无 pending 约定时同步函数自身安全跳过。
    """
    ok = _payment.recalc_payment_state_fee_adjustment(order_id, conn)
    if not ok or conn is None:
        return ok
    try:
        rows = conn.execute(
            "SELECT id, status, direction, adjust_type, amount, rate "
            "FROM order_fee_adjustments WHERE order_id = ?", (order_id,)).fetchall()
    except Exception:
        return ok   # 明细表尚未建（老库首触）→ 无需补同步
    try:
        order_row = get_order(order_id, conn=conn)
    except Exception:
        order_row = None
    for r in rows:
        fields = {'status': r['status'], 'direction': r['direction'],
                  'adjust_type': r['adjust_type'], 'amount': r['amount'],
                  'rate': r['rate']}
        target = _fee_adj_plan_sync_target(fields, order_row)
        if target == 0:
            continue
        try:
            _sync_adjustment_plan_append(order_id, r['id'], target, conn)
        except Exception as e:
            logger.warning('重算补同步并入失败 order=%s adj=%s: %s', order_id, r['id'], e)
    # Spec 75 卡 349：费用调整路径（增/改/执行/撤/删）同事务重算 net 后，整单已结算
    # 自动流水对齐新净额（该路径不经 update_order → 必须在此补一步；幂等）。
    try:
        o = order_row or get_order(order_id, conn=conn)
        if (o and (o.get('payment_mode') or 'simple') == 'simple'
                and enum_code_or_raw('payment', o.get('payment_status')) == 'settled'):
            _ensure_simple_settled_data(order_id, conn)
            _sync_simple_settled_autopay(order_id, conn)
    except Exception as e:
        logger.warning('Spec75 费用调整后整单已结算流水同步失败 order=%s: %s', order_id, e)
    return ok


def _recalc_payment_state(order_id: int, conn) -> bool:
    """转发壳：实现见 services.payment.recalc_payment_state（Spec 41 D17 唯一实现，Spec 46 迁出）。"""
    return _payment.recalc_payment_state(order_id, conn)


def add_payment(order_id: int, data: dict, conn=None) -> tuple:
    """新增一笔收款（Spec 26 §3.4 单事务状态机）。

    流程：订单存在 → 笔数 ≤ MAX_PAYMENTS_PER_ORDER → 模拟 Σ笔 ≤
    discounted_income+ε（先校验后写，with 内 return 不留半成品提交）→
    INSERT 流水 → 收齐判定（_settle_if_received_full）。返回 (True, 消息) /
    (False, 原因)。字段完整性校验在路由层 PaymentRecord（task-108）。
    """
    with _payment_write_ctx(conn) as c:
        order = get_order(order_id, conn=c)
        if not order:
            return (False, '订单不存在')
        cnt = c.execute(
            "SELECT COUNT(*) FROM order_payments WHERE order_id = ?", (order_id,)
        ).fetchone()[0]
        if cnt >= MAX_PAYMENTS_PER_ORDER:
            return (False, f'单笔订单收款记录最多 {MAX_PAYMENTS_PER_ORDER} 笔')
        # 卡 272：可选认领——plan_id 绑定一笔未收约定（事实认账），校验其归属与状态
        plan_id = data.get('plan_id')
        if plan_id not in (None, ''):
            try:
                plan_id = int(plan_id)
            except (TypeError, ValueError):
                return (False, '认领的约定编号无效')
            prow = c.execute(
                "SELECT id, order_id, status FROM order_payment_plans WHERE id = ?",
                (plan_id,)).fetchone()
            if not prow:
                return (False, '认领的约定不存在')
            if int(prow['order_id']) != order_id:
                return (False, '认领的约定不属于本单')
            if prow['status'] == 'settled':
                return (False, '该约定已到账，不能再认领收款')
            if prow['status'] == 'cancelled':
                return (False, '该约定已取消，不能再认领收款')
        try:
            amount = round(float(data.get('amount') or 0), 2)
        except (TypeError, ValueError):
            return (False, '收款金额无效')
        if not amount >= 0:  # 负值/NaN 落入 False 分支（not (NaN >= 0) 为 True）
            return (False, '收款金额无效')
        new_total = round(get_received_amount(order_id, conn=c) + amount, 2)
        # Spec 41 A1：上限口径由「折后」改为「应收净额」，与结算判据 / 待收 / 统计同源
        cap = float(order.get('actual_received') or 0)
        if new_total > cap + PAYMENT_EPSILON:
            over = round(new_total - cap, 2)
            return (False, f'累计到账将达 ¥{new_total:.2f}，超过应收净额 ¥{cap:.2f}（超出 ¥{over:.2f}）。'
                            f'若客户确实多付，请先在「费用调整」里补一条「客户违约 +」上调应收；'
                            f'若是约定金额不对，请直接改约定金额')
        c.execute(
            "INSERT INTO order_payments (order_id, paid_at, amount, note, plan_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (order_id, data.get('paid_at'), amount, data.get('note'), plan_id))
        if plan_id not in (None, ''):
            _sync_plan_settled_by_payments(plan_id, c)
        settled = _payment.settle_if_received_full(order, new_total, c)
        # Spec 72 阶段 1（卡 332）：部分到账（未收齐）统一重判 → 0<Σ<净额 → deposit_paid。
        # 收齐已走 settle_if_received_full；未收齐时补重判，保证「记一笔到账」与状态联动。
        if not settled:
            _payment.recalc_payment_state(order_id, c)
    return (True, '已收齐，自动结算' if settled else '')


def update_payment(payment_id: int, data: dict, conn=None) -> tuple:
    """修改一笔收款（同 add_payment 事务模型：先校验模拟 Σ → UPDATE → 收齐判定）。

    卡 272：支持 `plan_id` 认领变更（含取消认领 None），并按绑定流水合计重判新旧约定。"""
    with _payment_write_ctx(conn) as c:
        row = c.execute(
            "SELECT * FROM order_payments WHERE id = ?", (payment_id,)
        ).fetchone()
        if not row:
            return (False, '收款记录不存在')
        order = get_order(row['order_id'], conn=c)
        if not order:
            return (False, '订单不存在')
        old_plan_id = row['plan_id']

        # 卡 272：认领变更校验（显式传 plan_id 才改认领；保持原认领则跳过校验）
        new_plan_id = old_plan_id
        if 'plan_id' in data:
            new_plan_id = data.get('plan_id')
            if new_plan_id not in (None, ''):
                try:
                    new_plan_id = int(new_plan_id)
                except (TypeError, ValueError):
                    return (False, '认领的约定编号无效')
                prow = c.execute(
                    "SELECT id, order_id, status FROM order_payment_plans WHERE id = ?",
                    (new_plan_id,)).fetchone()
                if not prow:
                    return (False, '认领的约定不存在')
                if int(prow['order_id']) != row['order_id']:
                    return (False, '认领的约定不属于本单')
                if prow['status'] == 'settled':
                    return (False, '该约定已到账，不能再认领收款')
                if prow['status'] == 'cancelled':
                    return (False, '该约定已取消，不能再认领收款')
            else:
                new_plan_id = None

        if 'amount' in data:
            try:
                new_amount = round(float(data['amount'] or 0), 2)
            except (TypeError, ValueError):
                return (False, '收款金额无效')
            if not new_amount >= 0:
                return (False, '收款金额无效')
        else:
            new_amount = round(float(row['amount']), 2)
        # 模拟 Σ：其余笔合计 + 新本笔（替换口径）
        others = round(get_received_amount(row['order_id'], conn=c) - float(row['amount']), 2)
        new_total = round(others + new_amount, 2)
        # Spec 41 A1：上限口径同 add_payment，改取「应收净额」
        cap = float(order.get('actual_received') or 0)
        if new_total > cap + PAYMENT_EPSILON:
            over = round(new_total - cap, 2)
            return (False, f'累计到账将达 ¥{new_total:.2f}，超过应收净额 ¥{cap:.2f}（超出 ¥{over:.2f}）。'
                            f'若客户确实多付，请先在「费用调整」里补一条「客户违约 +」上调应收；'
                            f'若是约定金额不对，请直接改约定金额')
        c.execute(
            "UPDATE order_payments SET paid_at = ?, amount = ?, note = ?, plan_id = ? "
            "WHERE id = ?",
            (data.get('paid_at', row['paid_at']), new_amount,
             data.get('note', row['note']), new_plan_id, payment_id))
        # 卡 272：认领/金额变化后，旧约定与新约定按剩余绑定流水合计重判
        if old_plan_id is not None and old_plan_id != new_plan_id:
            _sync_plan_settled_by_payments(old_plan_id, c)
        if new_plan_id is not None:
            _sync_plan_settled_by_payments(new_plan_id, c)
        settled = _payment.settle_if_received_full(order, new_total, c)
        if not settled:
            # Spec 41 触点 b：金额下调等未收齐场景由统一重判回退（原只进不退）
            _payment.recalc_payment_state(row['order_id'], c)
    return (True, '已收齐，自动结算' if settled else '')


def delete_payment(payment_id: int, conn=None, allow_unarchive: bool = False) -> tuple:
    """删除一笔收款（Spec 41 触点 a）。

    Spec 37 D5：若该流水绑定了约定，把约定打回 pending（仅解绑，不回退订单状态）。
    Spec 41 A6：删除后经 `_recalc_payment_state` 统一重判收款状态，解除
    「删流水 → 已结算与 Σ笔 不一致 → 改单被拒」的死锁（原 D4「只进不退」
    在此触点的语义由「不自动回退」改为「按真实流水重判」）。

    Args:
        payment_id: 收款流水 ID。
        conn: 复用事务连接。
        allow_unarchive: 是否允许在归档前提不再成立时取消归档。**默认 False**
            —— 取消归档是「归档只置 1 不置 0」非破坏性约定的例外，必须由
            路由层在用户确认后显式传入（D4）。

    Returns:
        (是否成功, 消息)。
    """
    with _payment_write_ctx(conn) as c:
        row = c.execute(
            "SELECT id, order_id, plan_id FROM order_payments WHERE id = ?",
            (payment_id,)
        ).fetchone()
        if not row:
            return (False, '收款记录不存在')
        order_id = row['order_id']
        c.execute("DELETE FROM order_payments WHERE id = ?", (payment_id,))
        # 卡 272：按剩余绑定流水合计重判约定（部分到账不打回，满额仍保持已到账）
        if row['plan_id'] is not None:
            _sync_plan_settled_by_payments(row['plan_id'], c)

        # 触点 a：统一重判（人工状态 waived / debt 不参与，见 _recalc_payment_state）
        _payment.recalc_payment_state(order_id, c)
        logger.info('Spec41 触点a 订单 %s 删除流水 %s 后重判收款状态',
                    order_id, payment_id)

        if allow_unarchive:
            cur = c.execute(
                "SELECT is_archived, payment_status FROM orders WHERE id = ?",
                (order_id,)).fetchone()
            if cur and int(cur['is_archived'] or 0) == 1:
                status = enum_code_or_raw('payment', cur['payment_status'])
                if status not in ARCHIVE_PAID_STATUSES:
                    # 取消归档：归档前提（已结算 / 免收）已不成立；completed_at 快照保留
                    c.execute(
                        "UPDATE orders SET is_archived = 0 WHERE id = ?", (order_id,))
                    logger.info('Spec41 触点a 订单 %s 归档前提不成立，已取消归档',
                                order_id)
    return (True, '')


# ═══════════════════════════════════════════════════════════
# Spec 37 收款约定（待收台账）：约定是「计划」不是「钱」，不参与任何财务/统计口径（D7）
# ═══════════════════════════════════════════════════════════

# 终态订单的 pending 约定不计入待收（§6：完成/退单不催）。取值集合由 STAGE_META
# 与冻结转码表派生，不硬编码：兼容读未迁移老库的中文旧值。
def _terminal_stage_values() -> tuple:
    """全部终态阶段取值（code ∪ 已知中文旧标签）。"""
    codes = tuple(code for code, meta in STAGE_META.items() if meta.get('terminal'))
    legacy = tuple(label for label, code in LEGACY_LABEL_TO_CODE['stage'].items()
                   if code in codes)
    return codes + legacy


def _terminal_stage_exclusion(alias: str = 'o') -> tuple:
    """内部：`(SQL 片段, 参数列表)`，排除终态订单（R4 全参数绑定）。"""
    vals = _terminal_stage_values()
    return (f"{alias}.current_stage NOT IN ({','.join('?' for _ in vals)})", list(vals))


def _plans_outstanding_clause(alias_p: str = 'p', alias_o: str = 'o') -> tuple:
    """内部：未核销约定 + 订单非终态 的 WHERE 片段与参数（D7/D11，§6 完成/退单不催）。"""
    term_sql, term_params = _terminal_stage_exclusion(alias_o)
    return (f"{alias_p}.status = 'pending' AND {term_sql}", term_params)


# Spec 50（卡 231 / A03-5）：订单统一查询对象依赖注册—— 终态排除 SQL 片段（本函数已定义）
# + 「今日」延迟闭包注入。today_fn 必须传 lambda（延迟绑定），不可传 date.today 本身
# （否则测试冻结补丁失效，Spec 47 同款约束）。注册须置于被引用函数定义之后（否则 NameError）。
_query.init(terminal_stage_exclusion=_terminal_stage_exclusion,
            today_fn=lambda: date.today())

# Spec 62（卡 262）：阶段流程统一 resolver 依赖注册。工厂/解析函数均已定义（见上方），
# 传 lambda 延迟闭包避免冻结/补丁失效（Spec 47 同款约束）。default_flows_fn 恒返回
# 出厂默认流程，保证 resolver 回退不取用户第一条预设（卡 261 缺陷防护）。
_stage_flow.init(
    default_flows_fn=lambda: _resolver_default_flows(),
    stage_label_fn=lambda sid: enum_label('stage', sid),
    normalize_stage_fn=lambda v: enum_code_or_raw('stage', v),
    first_stage_id=ANCHOR_FIRST_NAME,
    last_stage_id=ANCHOR_LAST_NAME,
    refund_stage_id=get_refund_stage())


def list_plans(order_id: int, conn=None) -> list[dict]:
    """本单全部约定，按 id 升序（录入顺序）。

    卡 272：每行附带 bound_count / bound_total（绑定流水的笔数与合计），
    供约定卡片显示部分到账进度、删约定确认框提示级联删除笔数。"""
    own = conn is None
    c = get_db() if own else conn
    try:
        rows = c.execute(
            "SELECT p.*, "
            "(SELECT COUNT(*) FROM order_payments y WHERE y.plan_id = p.id) AS bound_count, "
            "(SELECT COALESCE(SUM(y.amount), 0) FROM order_payments y WHERE y.plan_id = p.id) AS bound_total "
            "FROM order_payment_plans p WHERE p.order_id = ? "
            "ORDER BY CASE WHEN p.sort_order IS NULL THEN 1 ELSE 0 END, p.sort_order ASC, p.id ASC",
            (order_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        if own:
            c.close()


# Spec 87：收款约定结构角色 — 英文 code，取代「中文 label 当身份证」的硬匹配。
# deposit=定金笔 / balance=尾款笔 / custom=自定义笔；NULL=历史数据（读取时惰性推导）。
PLAN_KINDS = ('deposit', 'balance', 'custom')


def _split_plan_rows(rows) -> tuple:
    """Spec 87：把约定行拆成 (定金行, 尾款行, 自定义行列表)。

    优先看 plan_kind（新数据）；全为 NULL（老数据）时按中文 label 惰性识别。
    这是全项目**唯一**保留中文 label 匹配的地方（只读兼容层），其余一律用 plan_kind。
    """
    rows = list(rows)
    if any(r.get('plan_kind') for r in rows):
        dep = next((r for r in rows if r.get('plan_kind') == 'deposit'), None)
        bal = next((r for r in rows if r.get('plan_kind') == 'balance'), None)
        custom = [r for r in rows if r.get('plan_kind') == 'custom']
    else:
        dep = next((r for r in rows if r.get('label') == '定金'), None)
        bal = next((r for r in rows if r.get('label') == '尾款'), None)
        custom = [r for r in rows if r.get('label') not in ('定金', '尾款')]
    return dep, bal, custom


def get_plan_structure(order_id: int, conn=None) -> dict:
    """Spec 87：单一判定入口——本单的收款约定结构（定金模式 / 多笔自定义 / 无）。

    返回 dict：
      {
        'kind': 'none' | 'deposit' | 'custom',
        'deposit_plan': <行或 None>,
        'balance_plan': <行或 None>,
        'custom_count': int,
      }
    判定：先看 plan_kind（新数据）；全为 NULL（老数据）时按中文 label 惰性推导。
    注意：本函数只读，不做任何写入（老数据回写由保存路径单独处理）。
    """
    plans = list_plans(order_id, conn=conn)
    if not plans:
        return {'kind': 'none', 'deposit_plan': None, 'balance_plan': None,
                'custom_count': 0}

    dep, bal, custom = _split_plan_rows(plans)
    if dep and bal and not custom:
        kind = 'deposit'
    else:
        kind = 'custom'
    return {'kind': kind, 'deposit_plan': dep, 'balance_plan': bal,
            'custom_count': len(custom)}


def _ensure_deposit_paid_data(order_id: int, conn) -> None:
    """Spec 72 阶段 0（卡 330）：分期单手选「已收定金」时自动补「定金」约定 + 到账流水。

    触发条件由调用方判定（installment + 用户入口 + deposit_paid + 无到账流水）：
    1) 找本单 label='定金' 的约定；没有则新建（amount = deposit；deposit<=0 用 balance）；
    2) 若该约定还没有绑定流水，则插入一笔到账流水（amount=约定金额、今日、认领该约定）；
    3) 调 `_sync_plan_settled_by_payments` 让约定按绑定流水合计变 settled。

    幂等：已有约定则复用；已有流水（Σ>0）则完全跳过（调用方已判定 Σ==0 才来）。
    """
    order = get_order(order_id, conn=conn)
    if not order:
        return
    if round(float(get_received_amount(order_id, conn=conn) or 0), 2) > 0:
        return   # 已有到账流水 → 无需补（手选只是补状态标签，不改账）
    # 目标金额：定金优先，其次尾款，全 0 则不补
    target_amt = round(float(order.get('deposit') or 0), 2)
    if target_amt <= 0:
        target_amt = round(float(order.get('balance') or 0), 2)
    if target_amt <= 0:
        return
    # 1) 找/建「定金」约定（Spec 87：按 plan_kind 找，老数据 label 兜底）
    plan_rows = [dict(r) for r in conn.execute(
        "SELECT id, label, plan_kind, amount FROM order_payment_plans "
        "WHERE order_id = ? ORDER BY id", (order_id,)).fetchall()]
    dep_plan, _bal, _cust = _split_plan_rows(plan_rows)
    if dep_plan:
        plan_id = dep_plan['id']
        if not dep_plan.get('plan_kind'):
            conn.execute(
                "UPDATE order_payment_plans SET plan_kind = 'deposit' WHERE id = ?",
                (plan_id,))
    else:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM order_payment_plans WHERE order_id = ?",
            (order_id,)).fetchone()[0]
        if cnt >= MAX_PLANS_PER_ORDER:
            return
        cur = conn.execute(
            "INSERT INTO order_payment_plans (order_id, label, amount, plan_kind) "
            "VALUES (?, '定金', ?, 'deposit')", (order_id, target_amt))
        plan_id = cur.lastrowid
    # 2) 该约定没有绑定流水 → 插一笔到账（认领到它）
    bound = conn.execute(
        "SELECT COUNT(*) FROM order_payments WHERE order_id = ? AND plan_id = ?",
        (order_id, plan_id)).fetchone()[0]
    if not bound:
        conn.execute(
            "INSERT INTO order_payments (order_id, paid_at, amount, note, plan_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (order_id, date.today().isoformat(), target_amt,
             '手动标记已收定金自动生成', plan_id))
    # 3) 约定按绑定流水合计重判（→ settled）
    _sync_plan_settled_by_payments(plan_id, conn)
    logger.info('Spec72 订单 %s 手选已收定金：自动补约定 %s + 流水 ¥%.2f',
                order_id, plan_id, target_amt)


# ── Spec 74 卡 345：整单（simple）已结算 ↔ 到账流水闭环 ─────────────────────
# 「已结算」不再只是一个状态标签：整单手选已结算时自动补一条差额流水，使
# Σ流水 == 应收净额（待收归零）；取消结清时回收这条自动生成的流水。
# 自动流水靠 note 识别（常量单处定义，补/删共用），用户手录流水不动。
_SIMPLE_SETTLE_NOTE = '手动标记已结算自动生成'


def _ensure_simple_settled_data(order_id: int, conn) -> None:
    """Spec 74 卡 345：整单手选「已结算」时自动补一条到账流水（Δ = 净额 − Σ流水）。

    幂等：已有自动流水（note=_SIMPLE_SETTLE_NOTE）→ 直接返回；净额 − Σ <= ε → 不补
    （已有足额流水）。Δ 恰为差额，插入后 Σ == 净额 → 待收 pending = 0。
    与 `_ensure_deposit_paid_data`（分期已收定金）同构，由 `update_order` 调用。
    """
    order = get_order(order_id, conn=conn)
    if not order:
        return
    auto = conn.execute(
        "SELECT COUNT(*) FROM order_payments WHERE order_id = ? AND note = ?",
        (order_id, _SIMPLE_SETTLE_NOTE)).fetchone()[0]
    if auto:
        return   # 已有自动流水 → 幂等跳过
    net = round(float(order.get('actual_received') or 0), 2)
    received = get_received_amount(order_id, conn=conn)
    delta = round(net - received, 2)
    if delta <= PAYMENT_EPSILON:
        return   # 已有足额流水（或 0 元单）→ 无需补
    if received + delta > net + PAYMENT_EPSILON:
        return   # 兜底：补后不得超应收净额
    conn.execute(
        "INSERT INTO order_payments (order_id, paid_at, amount, note, plan_id) "
        "VALUES (?, ?, ?, ?, NULL)",
        (order_id, date.today().isoformat(), delta, _SIMPLE_SETTLE_NOTE))
    logger.info('Spec74 订单 %s 手选已结算：自动补到账流水 ¥%.2f', order_id, delta)


_HEALTH_SETTLE_PAY_NOTE = '体检补录-已结算差额'


def _health_fill_settled_gap(order_id: int, conn) -> float:
    """数据检查修复：按差额补一条已结算流水（人工触发、幂等）。

    与 `_ensure_simple_settled_data` 的区别：后者（手选已结算时调）按整额补且
    「已有任一自动流水即跳过」，对「已有部分流水」的存量单不会补差额；
    体检修复必须按 Δ = 净额 − Σ流水 精确补齐（现有流水含手录与旧自动流水），
    补后 Σ == 净额，不再命中 settled_no_payment。

    幂等：Δ <= 0 直接返回 0；已补过（存在体检补录流水且已足额）Δ <= 0 不再补。
    返回本次补录金额（0 = 无需补）。不删除、不修改任何既有流水。
    """
    order = get_order(order_id, conn=conn)
    if not order:
        return 0.0
    net = round(float(order.get('actual_received') or 0), 2)
    received = get_received_amount(order_id, conn=conn)
    delta = round(net - received, 2)
    if delta <= PAYMENT_EPSILON:
        return 0.0
    conn.execute(
        "INSERT INTO order_payments (order_id, paid_at, amount, note, plan_id) "
        "VALUES (?, ?, ?, ?, NULL)",
        (order_id, date.today().isoformat(), delta, _HEALTH_SETTLE_PAY_NOTE))
    logger.info('数据检查修复 订单 %s 按差额补已结算流水 ¥%.2f（净额 %.2f − 已录 %.2f）',
                order_id, delta, net, received)
    return delta


def _remove_simple_settled_autopay(order_id: int, conn) -> int:
    """Spec 74 卡 345：整单取消结清时回收自动补的流水（只删自动生成的那条）。

    用户手录/其他备注的流水保留不动。返回删除笔数。
    """
    cur = conn.execute(
        "DELETE FROM order_payments WHERE order_id = ? AND note = ?",
        (order_id, _SIMPLE_SETTLE_NOTE))
    n = cur.rowcount or 0
    if n:
        logger.info('Spec74 订单 %s 取消已结算：回收自动补流水 %s 笔', order_id, n)
    return n


def _sync_simple_settled_autopay(order_id: int, conn) -> None:
    """Spec 75 卡 349：整单已结算后改价 → 自动流水金额对齐应收净额。

    target = net − Σ非自动流水（用户手录流水不动；自动流水是系统记账，随时对齐）。
      · 无自动流水：target > ε → 调 `_ensure_simple_settled_data` 补一条（存量/首次，D9）
      · target <= ε：删除自动流水（0 元不保留，D8；`net < 用户流水合计` 时由
        `_wf_calc_ctx.over_received` 渲染超收提示，本函数不处理）
      · 否则：把自动流水金额 UPDATE 为 target（差额 ≤ ε 幂等不动）；多条自动流水归并一条
    """
    order = get_order(order_id, conn=conn)
    if not order:
        return
    net = round(float(order.get('actual_received') or 0), 2)
    rows = conn.execute(
        "SELECT id, amount FROM order_payments WHERE order_id = ? AND note = ? "
        "ORDER BY id", (order_id, _SIMPLE_SETTLE_NOTE)).fetchall()
    total = round(sum(float(r['amount'] or 0) for r in rows), 2)
    others = round(get_received_amount(order_id, conn=conn) - total, 2)
    target = round(net - others, 2)
    if not rows:
        if target > PAYMENT_EPSILON:
            _ensure_simple_settled_data(order_id, conn)
        return
    if target <= PAYMENT_EPSILON:
        conn.execute("DELETE FROM order_payments WHERE order_id = ? AND note = ?",
                     (order_id, _SIMPLE_SETTLE_NOTE))
        if others > net + PAYMENT_EPSILON:
            logger.info('Spec75 订单 %s 已结算改价后超收：Σ用户流水 %.2f > 净额 %.2f',
                        order_id, others, net)
        return
    if len(rows) > 1:   # 兜底：历史多条自动流水归并为一条（去重）
        conn.execute(
            "DELETE FROM order_payments WHERE order_id = ? AND note = ? AND id != ?",
            (order_id, _SIMPLE_SETTLE_NOTE, rows[0]['id']))
        total = round(float(rows[0]['amount'] or 0), 2)
    if abs(target - total) <= PAYMENT_EPSILON:
        return   # 幂等：金额一致不动
    conn.execute("UPDATE order_payments SET amount = ? WHERE id = ?",
                 (target, rows[0]['id']))
    logger.info('Spec75 订单 %s 已结算改价：自动流水 ¥%.2f → ¥%.2f',
                order_id, total, target)


def _plan_row_raw(plan_id: int, conn) -> dict | None:
    row = conn.execute(
        "SELECT * FROM order_payment_plans WHERE id = ?", (plan_id,)).fetchone()
    return dict(row) if row else None


def add_plan(order_id: int, data: dict, conn=None) -> tuple:
    """新增一笔收款约定（D3：标签/金额/预计回款月均可缺省）。
    返回 (True, '') / (False, 原因)。"""
    with _payment_write_ctx(conn) as c:
        order = get_order(order_id, conn=c)
        if not order:
            return (False, '订单不存在')
        cnt = c.execute(
            "SELECT COUNT(*) FROM order_payment_plans WHERE order_id = ?",
            (order_id,)).fetchone()[0]
        if cnt >= MAX_PLANS_PER_ORDER:
            return (False, f'单笔订单收款约定最多 {MAX_PLANS_PER_ORDER} 笔')
        try:
            amount = round(float(data.get('amount') or 0), 2)
        except (TypeError, ValueError):
            return (False, '约定金额无效')
        if not amount >= 0:  # 负值/NaN 均落入 False（not (NaN >= 0) 为 True）
            return (False, '约定金额无效')
        label = str(data.get('label') or '').strip() or '尾款'
        month = str(data.get('expected_month') or '').strip() or None
        # Spec 87：写入结构角色（英文 code）。显式传 deposit/balance 优先；
        # 否则按 label 推断（'定金'→deposit、'尾款'→balance、其它→custom），
        # 保证旧调用方（只传 label）仍得到正确结构。
        raw_kind = data.get('plan_kind')
        if raw_kind in PLAN_KINDS:
            plan_kind = raw_kind
        elif label == '定金':
            plan_kind = 'deposit'
        elif label == '尾款':
            plan_kind = 'balance'
        else:
            plan_kind = 'custom'
        c.execute(
            "INSERT INTO order_payment_plans (order_id, label, amount, expected_month, plan_kind) "
            "VALUES (?, ?, ?, ?, ?)", (order_id, label, amount, month, plan_kind))
    return (True, '')


def align_plans_to_deposit_balance(order_id: int, conn=None) -> tuple:
    """卡 274 / Spec 77：一键把「定金」「尾款」约定对齐到订单的【应收净额】（幂等 upsert）。

    不写死定尾形式：只认 plan_kind / label 的「定金」「尾款」约定——存在则更新其金额、
    不存在则新增；用户其它自定义约定（阶段款等）原样保留，重复调用不叠加。

    口径（Spec 77 + 2026-12-23 净额口径修复）：约定是「应收净额」的拆分，必须等于
    `order_net_receivable()`（= 应报总额 − 平台手续费，已含已执行费用调整）。
    - **已到账/有绑定流水的约定金额保持不动**（钱已收是事实，金额不被打乱）。
    - 未到账的「定金」「尾款」约定按净额重拆，且让尾款承接剩余（= 应收净额 − 已到账约定之和 −
      其它自定义未收约定），保证合计 = 应收净额、gap 归零。
    - 无手续费（net == 应报总额）时折算系数为 1.0，与历史行为逐位一致。
    """
    with _payment_write_ctx(conn) as c:
        order = get_order(order_id, conn=c)
        if not order:
            return (False, '订单不存在')
        net = order_net_receivable(order_id, conn=c)
        ratio = _plan_net_ratio(order_id, c)
        pct = order.get('discount_pct')
        dep_base = round(float(order.get('deposit') or 0), 2)

        # 现有约定（含绑定流水数）：判断哪些已到账/已绑定 → 金额锁住不动
        existing_rows = c.execute(
            "SELECT p.id, p.label, p.plan_kind, p.amount, p.status, "
            "(SELECT COUNT(*) FROM order_payments y WHERE y.plan_id = p.id) AS bound_count "
            "FROM order_payment_plans p WHERE p.order_id = ? ORDER BY p.id",
            (order_id,)).fetchall()
        existing_rows = [dict(r) for r in existing_rows]
        locked_ids = set()
        locked_amount = 0.0
        for r in existing_rows:
            if r['status'] == 'settled' or int(r['bound_count'] or 0) > 0:
                locked_ids.add(r['id'])
                locked_amount += float(r['amount'] or 0)
        dep_row, bal_row, custom_rows = _split_plan_rows(existing_rows)
        # 其它自定义约定（非定金/尾款、未到账）也先按原额扣减，尾款承接剩余
        other_unlocked = sum(
            float(r['amount'] or 0) for r in custom_rows
            if r['id'] not in locked_ids)

        # 定金：已到账则不动；未到账按净额折算重拆（扣手续费）
        if dep_row is not None and dep_row['id'] in locked_ids:
            dep_target = round(float(dep_row['amount'] or 0), 2)
        else:
            # Spec 83：折后金额走 calc_discounted（含折扣取整方式），与 calc_financials 同源
            dep_target = round(_finance.calc_discounted(
                dep_base, pct, rounding=order.get('discount_rounding')) * ratio, 2)
            if dep_target > net:
                dep_target = net
        # 尾款：承接剩余（应收净额 − 已到账约定 − 其它未收自定义约定）
        bal_target = round(net - locked_amount - other_unlocked
                           - (dep_target if (dep_row is None or dep_row['id'] not in locked_ids) else 0), 2)
        if bal_target < 0:
            bal_target = 0.0

        targets = []
        if dep_row is None or dep_row['id'] not in locked_ids:
            targets.append(('定金', 'deposit', dep_target,
                            dep_row['id'] if dep_row is not None else None))
        if bal_row is None or bal_row['id'] not in locked_ids:
            targets.append(('尾款', 'balance', bal_target,
                            bal_row['id'] if bal_row is not None else None))
        touched = 0
        for label, kind, amount, row_id in targets:
            if amount <= 0:
                continue
            if row_id is not None:
                c.execute("UPDATE order_payment_plans SET amount = ? WHERE id = ?",
                          (amount, row_id))
                # Spec 87：顺手把老数据的 plan_kind 补上（只写新列，不动 label/amount 语义）
                c.execute(
                    "UPDATE order_payment_plans SET plan_kind = ? "
                    "WHERE id = ? AND plan_kind IS NULL", (kind, row_id))
            else:
                cnt = c.execute(
                    "SELECT COUNT(*) FROM order_payment_plans WHERE order_id = ?",
                    (order_id,)).fetchone()[0]
                if cnt >= MAX_PLANS_PER_ORDER:
                    return (False, f'单笔订单收款约定最多 {MAX_PLANS_PER_ORDER} 笔')
                c.execute(
                    "INSERT INTO order_payment_plans (order_id, label, amount, plan_kind) "
                    "VALUES (?, ?, ?, ?)", (order_id, label, amount, kind))
            touched += 1
        # 对齐已把未到账的定金/尾款按【应收净额】重拆（含已执行费用调整与手续费扣减），
        # 不再重放并入（否则会重复叠加）；只按净额口径重建并入留痕，保持计划侧来源展示。
        _rebuild_fee_adjustment_plan_links(order_id, c)
    return (True, f'已对齐 {touched} 笔约定（定金/尾款）')


def preview_align_plans(order_id: int, conn=None) -> dict:
    """Spec 77 卡 C：「核验总价」预览（只读，不改任何数据）。

    算出「按当前折后应收重拆后的定金/尾款约定」并与现有约定对比，
    供前端展示「改动前 → 改动后」让用户确认后再调用 align_plans_to_deposit_balance。

    返回：
      {ok, net, plans_total, gap, open_amount, rows: [{label, before, after, changed}],
       note, error}
      - before: 当前 label 匹配第一条约定的金额（没有则 None）
      - after: 对齐后该约定的金额（含费用调整并入后的尾款）
    仅定金/尾款会被对齐；其它自定义约定不动。
    """
    own = conn is None
    c = conn or get_db()
    try:
        order = get_order(order_id, conn=c)
        if not order:
            return {'ok': False, 'error': '订单不存在'}
        if (order.get('payment_mode') or 'simple') != 'installment':
            return {'ok': False, 'error': '仅分多次收款的订单有收款约定，无需核验'}
        net = order_net_receivable(order_id, conn=c)
        ratio = _plan_net_ratio(order_id, c)
        pct = order.get('discount_pct')
        dep_base = round(float(order.get('deposit') or 0), 2)

        existing_rows = c.execute(
            "SELECT p.id, p.label, p.plan_kind, p.amount, p.status, "
            "(SELECT COUNT(*) FROM order_payments y WHERE y.plan_id = p.id) AS bound_count "
            "FROM order_payment_plans p WHERE p.order_id = ? ORDER BY p.id",
            (order_id,)).fetchall()
        existing_rows = [dict(r) for r in existing_rows]
        locked_ids = set()
        locked_amount = 0.0
        for r in existing_rows:
            if r['status'] == 'settled' or int(r['bound_count'] or 0) > 0:
                locked_ids.add(r['id'])
                locked_amount += float(r['amount'] or 0)
        dep_row, bal_row, custom_rows = _split_plan_rows(existing_rows)
        other_unlocked = sum(
            float(r['amount'] or 0) for r in custom_rows
            if r['id'] not in locked_ids)

        # 定金（已到账不动；未到账按净额折算重拆，已扣手续费）
        if dep_row is not None and dep_row['id'] in locked_ids:
            dep_after = round(float(dep_row['amount'] or 0), 2)
        else:
            # Spec 83：折后金额走 calc_discounted（含折扣取整方式），与 calc_financials 同源
            dep_after = round(_finance.calc_discounted(
                dep_base, pct, rounding=order.get('discount_rounding')) * ratio, 2)
            if dep_after > net:
                dep_after = net
        # 尾款承接剩余（应收净额已含已执行费用调整与手续费扣减，无需再单独并加）
        bal_after = round(net - locked_amount - other_unlocked
                          - (dep_after if (dep_row is None or dep_row['id'] not in locked_ids) else 0), 2)
        if bal_after < 0:
            bal_after = 0.0
        if bal_row is not None and bal_row['id'] in locked_ids:
            bal_after = round(float(bal_row['amount'] or 0), 2)

        # Spec 87：按结构角色取，不再按中文 label 索引
        before_dep, before_bal, _c = _split_plan_rows(list_plans(order_id, conn=c))
        rows = [
            {'label': '定金', 'before': round(float(before_dep['amount']), 2) if before_dep else None,
             'after': dep_after, 'changed': (not before_dep) or abs(float(before_dep['amount']) - dep_after) > 0.005},
            {'label': '尾款', 'before': round(float(before_bal['amount']), 2) if before_bal else None,
             'after': bal_after, 'changed': (not before_bal) or abs(float(before_bal['amount']) - bal_after) > 0.005},
        ]
        plans_total = round(sum(float(p['amount']) for p in list_plans(order_id, conn=c)), 2)
        gap = round(plans_total - net, 2)
        return {
            'ok': True,
            'net': net,
            'plans_total': plans_total,
            'gap': gap,
            'discount_pct': pct,
            'discount_rounding': order.get('discount_rounding') or DEFAULT_VIP_DISCOUNT_ROUNDING,
            'rows': rows,
            'note': ('核验将把未到账的「定金」「尾款」按应收净额（已扣手续费、含已执行费用调整）重拆；'
                     '已到账/已绑定流水的约定金额不动，其它自定义约定不受影响。'),
        }
    finally:
        if own:
            c.close()


def _replay_fee_adjustment_plan_links(order_id: int, conn) -> None:
    """内部：清掉本单并入留痕后，按已执行「加钱·定额」调整幂等重放并入。

    供「对齐到定金/尾款」等重写了定金/尾款金额的路径做善后——对齐覆盖后旧并入
    不再成立，必须先删留痕再重放，否则 `_sync_adjustment_plan_append` 看到
    「已并入额 == 目标额」会当幂等跳过，差额永远补不回。异常只告警不阻断主流程。
    """
    try:
        _ensure_fee_tables(conn)
        conn.execute(
            "DELETE FROM order_fee_adjustment_plans WHERE adjustment_id IN "
            "(SELECT id FROM order_fee_adjustments WHERE order_id = ?)", (order_id,))
        rows = conn.execute(
            "SELECT id, status, direction, adjust_type, amount, rate FROM order_fee_adjustments "
            "WHERE order_id = ?", (order_id,)).fetchall()
        order_row = get_order(order_id, conn=conn)
        for r in rows:
            fields = {'status': r['status'], 'direction': r['direction'],
                      'adjust_type': r['adjust_type'], 'amount': r['amount'],
                      'rate': r['rate']}
            target = _fee_adj_plan_sync_target(fields, order_row)
            if target == 0:
                continue
            _sync_adjustment_plan_append(order_id, r['id'], target, conn)
    except Exception as e:   # 不阻断对齐主流程
        logger.warning('对齐后重放费用调整并入失败 order=%s: %s', order_id, e)


def _rebuild_fee_adjustment_plan_links(order_id: int, conn) -> None:
    """内部：对齐到应收净额后重建并入留痕（只刷新留痕表，不再改动计划金额）。

    对齐已按净额一次性重拆定金/尾款（含已执行费用调整与手续费扣减），若再调用
    `_replay_fee_adjustment_plan_links` 会把同一笔调整重复并入。此处先清旧留痕，
    再按每笔已执行调整的原始差额登记来源金额，供计划行标注差额来源（G2-③）。
    异常只告警不阻断对齐主流程。
    """
    try:
        _ensure_fee_tables(conn)
        conn.execute(
            "DELETE FROM order_fee_adjustment_plans WHERE adjustment_id IN "
            "(SELECT id FROM order_fee_adjustments WHERE order_id = ?)", (order_id,))
        rows = conn.execute(
            "SELECT id, status, direction, adjust_type, amount, rate FROM order_fee_adjustments "
            "WHERE order_id = ?", (order_id,)).fetchall()
        if not rows:
            return
        order_row = get_order(order_id, conn=conn)
        pend = [dict(r) for r in conn.execute(
            "SELECT id, label, plan_kind FROM order_payment_plans "
            "WHERE order_id = ? AND status = 'pending' ORDER BY id DESC",
            (order_id,)).fetchall()]
        _dep, bal_row, _cust = _split_plan_rows(pend)
        plan_id = bal_row['id'] if bal_row else (pend[0]['id'] if pend else None)
        if plan_id is None:
            return
        for r in rows:
            fields = {'status': r['status'], 'direction': r['direction'],
                      'adjust_type': r['adjust_type'], 'amount': r['amount'],
                      'rate': r['rate']}
            target = round(_fee_adj_plan_sync_target(fields, order_row), 2)
            if target == 0:
                continue
            conn.execute(
                "INSERT INTO order_fee_adjustment_plans "
                "(adjustment_id, order_id, plan_id, amount) VALUES (?, ?, ?, ?)",
                (r['id'], order_id, plan_id, target))
    except Exception as e:   # 不阻断对齐主流程
        logger.warning('对齐后重建费用调整留痕失败 order=%s: %s', order_id, e)


def update_plan(plan_id: int, data: dict, conn=None) -> tuple:
    """修改约定内容（标签/金额/预计回款月）。状态不可由此改动——核销只走
    settle_plan（D5：防止前端直改状态造成「有 settled 计划却无绑定流水」）。"""
    with _payment_write_ctx(conn) as c:
        plan = _plan_row_raw(plan_id, c)
        if not plan:
            return (False, '约定不存在')
        if 'amount' in data:
            try:
                amount = round(float(data.get('amount') or 0), 2)
            except (TypeError, ValueError):
                return (False, '约定金额无效')
            if not amount >= 0:
                return (False, '约定金额无效')
        else:
            amount = round(float(plan['amount']), 2)
        label = str(data.get('label') or '').strip() or plan['label']
        if 'expected_month' in data:
            month = str(data.get('expected_month') or '').strip() or None
        else:
            month = plan['expected_month']
        c.execute(
            "UPDATE order_payment_plans SET label = ?, amount = ?, expected_month = ? "
            "WHERE id = ?", (label, amount, month, plan_id))
        # Spec 72 阶段 1（卡 332）：改约定后统一重判（不改 Σ，幂等；与删/核销同源）
        _payment.recalc_payment_state(plan['order_id'], c)
    return (True, '')


def delete_plan(plan_id: int, conn=None, allow_unarchive: bool = False) -> tuple:
    """删除约定。

    卡 272（用户拍板）：**级联删除绑定流水**——约定是计划，流水是其「到账事实」的
    绑定记录；删约定即撤销这笔约定及其到账绑定。复用 `delete_payment` 完整链路
    （收齐重判、收款状态重判、归档保护），不裸 DELETE，避免残留已结算/已归档不一致。
    `allow_unarchive` 透传给级联删除（默认不取消归档，同单笔删流水）。
    返回 (True, 消息)，消息含连带删除笔数（供路由提示）。
    """
    with _payment_write_ctx(conn) as c:
        plan = _plan_row_raw(plan_id, c)
        if not plan:
            return (False, '约定不存在')
        # Spec 87：定金模式下「定金」「尾款」是固定结构两笔，不可单独删除（金额可改）。
        # 判定用结构角色（plan_kind；老数据按 _split_plan_rows 兜底）而非中文 label。
        st = get_plan_structure(plan['order_id'], conn=c)
        if st['kind'] == 'deposit':
            dep_id = st['deposit_plan']['id'] if st['deposit_plan'] else None
            bal_id = st['balance_plan']['id'] if st['balance_plan'] else None
            if plan_id in (dep_id, bal_id):
                # 2026-12-23：文案明确指向真正的解禁入口——「收款结构 → 多笔自定义」，
                # 而非「收款方式」（一次收清 / 多次收款 不解除该限制）。
                return (False, '定金与尾款是定金模式的固定两笔，不能删除；请在「收款结构」中切换为「多笔自定义」后再删')
        bound = c.execute(
            "SELECT id FROM order_payments WHERE plan_id = ?", (plan_id,)).fetchall()
        deleted = 0
        for r in bound:
            ok, _ = delete_payment(r['id'], conn=c, allow_unarchive=allow_unarchive)
            if ok:
                deleted += 1
        c.execute("DELETE FROM order_payment_plans WHERE id = ?", (plan_id,))
        if bound:
            logger.info('Spec62 删除约定 %s（订单 %s）：级联删除 %d 笔绑定流水',
                        plan_id, plan['order_id'], deleted)
    msg = f'已连带删除 {deleted} 笔到账流水' if deleted else ''
    return (True, msg)


def settle_plan(plan_id: int, data: dict, conn=None) -> tuple:
    """一键核销（D5）：校验计划 pending → 复用 add_payment 生成到账流水（含封顶校验、
    收齐自动结算与归档链 R17）→ 回写 plan_id 绑定与计划状态，全程同一事务。
    到账金额默认取约定金额，可由 data['amount'] 覆盖。

    卡 272：认领状态改由 `_sync_plan_settled_by_payments` 按绑定流水合计派生，
    与手动认领走同一条链路（单一事实源）。"""
    with _payment_write_ctx(conn) as c:
        plan = _plan_row_raw(plan_id, c)
        if not plan:
            return (False, '约定不存在')
        if plan['status'] != 'pending':
            return (False, '该约定已核销，不重复入账')
        order_id = plan['order_id']
        amount = plan['amount'] if data.get('amount') in (None, '') else data.get('amount')
        paid_at = data.get('paid_at') or date.today().isoformat()
        payload = {'paid_at': paid_at, 'amount': amount,
                   'note': data.get('note') or f"约定核销 · {plan['label']}",
                   'plan_id': plan_id}
        ok, msg = add_payment(order_id, payload, conn=c)
        if not ok:
            return (False, msg)
    return (True, msg or '已核销')


def _sync_plan_settled_by_payments(plan_id: int, conn) -> None:
    """卡 272：按「绑定流水合计」重判约定状态（单一事实源，认领/删流水/改金额共用）。

    约定是计划、流水是事实——状态由事实派生，而非靠删流水时盲目打回：
    - 绑定流水合计 ≥ 约定金额 且 > 0 → settled（写 settled_at）
    - 否则 → pending（清 settled_at）
    cancelled 约定不参与（用户显式取消的约定保持取消）。
    """
    plan = _plan_row_raw(plan_id, conn)
    if not plan or plan['status'] == 'cancelled':
        return
    total = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM order_payments WHERE plan_id = ?",
        (plan_id,)).fetchone()[0]
    amount = round(float(plan['amount'] or 0), 2)
    if float(total) > 0 and float(total) + PAYMENT_EPSILON >= amount:
        # settled_at 取「最后一笔到账日」——核销完成时刻是业务时间，非系统时间
        last_paid = conn.execute(
            "SELECT MAX(paid_at) FROM order_payments WHERE plan_id = ?",
            (plan_id,)).fetchone()[0]
        conn.execute(
            "UPDATE order_payment_plans SET status = 'settled', settled_at = ? "
            "WHERE id = ?", (last_paid, plan_id))
    else:
        conn.execute(
            "UPDATE order_payment_plans SET status = 'pending', settled_at = NULL "
            "WHERE id = ?", (plan_id,))


# Spec 87：弹窗勾选「已收」自动生成的流水备注前缀（识别可回收的自动流水，手录流水不动）
_CHECK_TOGGLE_NOTE = '勾选已收自动生成'


def toggle_plan_received(order_id: int, kind: str, received: bool, conn=None) -> tuple:
    """Spec 87：弹窗勾选「定金已收 / 尾款已收」——勾上=确认收到钱，取消=撤销自动认定的到账。

    勾上（received=True）：
      - 找结构笔（kind='deposit'/'balance'）；没有则不成（返回 False）
      - 若该约定已 settled → 幂等返回成功
      - 否则：若该约定没有绑定流水 → 插一笔到账（金额=约定额，今日，note 带自动标记，
        plan_id 绑定）；已有手录流水则只重判状态（不重复插）
      - `_sync_plan_settled_by_payments` → settled
      - `_payment.recalc_payment_state` 重判收款状态
    取消（received=False）：
      - 只回收「自动生成」的绑定流水；若该约定存在用户手录流水 → 拒绝并提示（Q3 建议）
      - 重判约定状态 + 收款状态
    """
    with _payment_write_ctx(conn) as c:
        order = get_order(order_id, conn=c)
        if not order:
            return (False, '订单不存在')
        st = get_plan_structure(order_id, conn=c)
        plan = st['deposit_plan'] if kind == 'deposit' else st['balance_plan']
        if not plan:
            return (False, '该订单没有对应的定金/尾款约定')
        plan_id = plan['id']
        if received:
            if plan['status'] == 'settled':
                return (True, '已确认到账')
            bound = c.execute(
                "SELECT COUNT(*) FROM order_payments WHERE order_id = ? AND plan_id = ?",
                (order_id, plan_id)).fetchone()[0]
            if not bound:
                amt = round(float(plan['amount'] or 0), 2)
                if amt > 0:
                    c.execute(
                        "INSERT INTO order_payments (order_id, paid_at, amount, note, plan_id) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (order_id, date.today().isoformat(), amt,
                         f'{_CHECK_TOGGLE_NOTE}（{plan["label"]}）', plan_id))
            _sync_plan_settled_by_payments(plan_id, c)
            _payment.recalc_payment_state(order_id, c)
            return (True, '已确认到账')
        # 取消勾选
        manual = c.execute(
            "SELECT COUNT(*) FROM order_payments WHERE order_id = ? AND plan_id = ? "
            "AND COALESCE(note, '') NOT LIKE ?",
            (order_id, plan_id, f'{_CHECK_TOGGLE_NOTE}%')).fetchone()[0]
        if manual:
            return (False, '该笔存在手动录入的到账记录，请先在详情页处理')
        c.execute(
            "DELETE FROM order_payments WHERE order_id = ? AND plan_id = ? "
            "AND note LIKE ?", (order_id, plan_id, f'{_CHECK_TOGGLE_NOTE}%'))
        _sync_plan_settled_by_payments(plan_id, c)
        _payment.recalc_payment_state(order_id, c)
        return (True, '已取消到账确认')


def switch_plan_structure(order_id: int, target: str, conn=None) -> tuple:
    """Spec 87：切换收款结构（D9/D10/切换矩阵）。

    target: 'simple'（一次收清） | 'deposit'（定金模式）
    规则（spec §6.1）：
      - 多笔自定义 → 定金/一次收清：**禁止**
      - 定金模式 → 一次收清：定金 + 尾款合并 = 总价（删约定，已收流水保留为整单流水）
      - 一次收清 → 定金模式：默认对半拆（定金 = round(总价/2, 2)，尾款 = 总价 − 定金）
    """
    with _payment_write_ctx(conn) as c:
        order = get_order(order_id, conn=c)
        if not order:
            return (False, '订单不存在')
        cur_mode = order.get('payment_mode') or 'simple'
        st = get_plan_structure(order_id, conn=c)
        if target == 'simple':
            if cur_mode == 'simple':
                return (True, '')
            if st['kind'] == 'custom':
                return (False, '已有多笔约定，无法直接切为一次收清；请先到详情页删减约定')
            # 与 update_order 的 D12③ 同口径：已有到账流水时不能直接切一次收清
            cnt = c.execute(
                "SELECT COUNT(*) FROM order_payments WHERE order_id = ?", (order_id,)
            ).fetchone()[0]
            if cnt:
                return (False, f'本单已有 {cnt} 笔收款记录，清空后才能切回一次收清')
            # 定金模式 → 一次收清：删约定（流水保留，plan_id 置空）
            c.execute("UPDATE order_payments SET plan_id = NULL WHERE order_id = ?",
                      (order_id,))
            c.execute("DELETE FROM order_payment_plans WHERE order_id = ?", (order_id,))
            c.execute("UPDATE orders SET payment_mode = 'simple' WHERE id = ?", (order_id,))
            _payment.recalc_payment_state(order_id, c)
            return (True, '已切为一次收清（定金+尾款合并为总价）')
        if target == 'deposit':
            if cur_mode == 'installment':
                if st['kind'] == 'deposit':
                    return (True, '')
                if st['kind'] == 'custom':
                    plans = list_plans(order_id, conn=c)
                    if len(plans) == 2:
                        # 恰有两笔自定义约定 → 直接标为定金/尾款（金额不动），结构变为定金模式
                        c.execute(
                            "UPDATE order_payment_plans SET plan_kind = 'deposit' "
                            "WHERE id = ?", (plans[0]['id'],))
                        c.execute(
                            "UPDATE order_payment_plans SET plan_kind = 'balance' "
                            "WHERE id = ?", (plans[1]['id'],))
                        _payment.recalc_payment_state(order_id, c)
                        return (True, '已切为定金模式（两笔约定分别记为定金/尾款）')
                    return (False, '多笔约定无法直接转为定金模式；请先在详情页删减为定金+尾款两笔')
                # 无约定（installment 但没约定）→ 新建对半拆
            income = round(float(order.get('income') or 0), 2)
            # Spec 87 方向 B：平台单填了「平台留档」时，线下金额 = 总价 − 留档（约定以线下为基数）
            pa = order.get('platform_amount')
            try:
                pa_f = round(float(pa), 2) if pa not in (None, '') else 0.0
            except (TypeError, ValueError):
                pa_f = 0.0
            sale_base = round(income - pa_f, 2) if 0 < pa_f < income else income
            dep = round(sale_base / 2, 2)
            bal = round(sale_base - dep, 2)
            c.execute("UPDATE orders SET payment_mode = 'installment' WHERE id = ?",
                      (order_id,))
            c.execute(
                "INSERT INTO order_payment_plans (order_id, label, amount, plan_kind) "
                "VALUES (?, '定金', ?, 'deposit')", (order_id, dep))
            c.execute(
                "INSERT INTO order_payment_plans (order_id, label, amount, plan_kind) "
                "VALUES (?, '尾款', ?, 'balance')", (order_id, bal))
            _payment.recalc_payment_state(order_id, c)
            return (True, '已切为定金模式（定金/尾款按总价对半拆）')
        if target == 'custom':
            # 多笔自定义（spec §6.1：一次收清 → 多笔允许；定金模式 → 多笔允许）
            if cur_mode == 'installment' and st['kind'] == 'custom':
                return (True, '')
            income = round(float(order.get('income') or 0), 2)
            pa = order.get('platform_amount')
            try:
                pa_f = round(float(pa), 2) if pa not in (None, '') else 0.0
            except (TypeError, ValueError):
                pa_f = 0.0
            sale_base = round(income - pa_f, 2) if 0 < pa_f < income else income
            if cur_mode == 'simple' or st['kind'] == 'none':
                # 一次收清 → 多笔自定义：生成 1 笔 custom 约定 = 线下金额
                dep = round(sale_base / 2, 2)
                bal = round(sale_base - dep, 2)
                c.execute("UPDATE orders SET payment_mode = 'installment' WHERE id = ?",
                          (order_id,))
                c.execute(
                    "INSERT INTO order_payment_plans (order_id, label, amount, plan_kind) "
                    "VALUES (?, '阶段款', ?, 'custom')", (order_id, dep))
                c.execute(
                    "INSERT INTO order_payment_plans (order_id, label, amount, plan_kind) "
                    "VALUES (?, '尾款', ?, 'balance')", (order_id, bal))
            else:
                # 定金模式 → 多笔自定义：把结构两笔标为 custom（保留金额/流水）
                c.execute(
                    "UPDATE order_payment_plans SET plan_kind = 'custom' "
                    "WHERE order_id = ? AND plan_kind IN ('deposit', 'balance')",
                    (order_id,))
            _payment.recalc_payment_state(order_id, c)
            return (True, '已切为多笔自定义（可在详情页增删约定）')
        return (False, '未知的收款结构')


def plan_outstanding_rows(conn=None) -> list[dict]:
    """待收行集（首页卡片与列表合计共用）。含「已挂 N 天」派生（D11：
    基准日 completed_at → scheduled_end → 约定录入日，仅作排序参考，不参与判定）。
    返回按挂账天数降序。"""
    own = conn is None
    c = get_db() if own else conn
    clause, clause_params = _plans_outstanding_clause()
    try:
        rows = c.execute(
            "SELECT p.id AS plan_id, p.order_id, p.label, p.amount, p.expected_month, "
            "p.created_at, o.project_name, o.completed_at, o.scheduled_end, "
            "c.name AS customer_name "
            "FROM order_payment_plans p "
            f"JOIN orders o ON o.id = p.order_id AND {alive_orders_sql('o')} "
            "LEFT JOIN customers c ON c.id = o.customer_id "
            f"WHERE {clause}", clause_params).fetchall()
    finally:
        if own:
            c.close()
    today = date.today()
    out: list[dict] = []
    for r in rows:
        base = (r['completed_at'] or '')[:10] or (r['scheduled_end'] or '')[:10] \
            or (r['created_at'] or '')[:10]
        try:
            days = max(0, (today - date.fromisoformat(base)).days) if base else 0
        except ValueError:
            days = 0
        item = dict(r)
        item['days_outstanding'] = days
        item['amount'] = round(float(item['amount']), 2)
        out.append(item)
    out.sort(key=lambda x: (-x['days_outstanding'], x['plan_id']))
    return out


def plan_outstanding_summary(conn=None) -> dict:
    """待收汇总：{'count','amount','by_customer'}，只统计 pending 且非终态（D7/D8）。"""
    rows = plan_outstanding_rows(conn=conn)
    by_customer: dict[str, dict] = {}
    for r in rows:
        name = r['customer_name'] or '未关联客户'
        bucket = by_customer.setdefault(name, {'name': name, 'count': 0, 'amount': 0.0})
        bucket['count'] += 1
        bucket['amount'] = round(bucket['amount'] + r['amount'], 2)
    return {
        'count': len(rows),
        'amount': round(sum(r['amount'] for r in rows), 2),
        'by_customer': sorted(by_customer.values(),
                             key=lambda x: (-x['amount'], -x['count'])),
    }


def plan_outstanding_map(order_ids: list[int]) -> dict[int, dict]:
    """按订单聚合未收约定（卡 200 列表行内「待收 ¥X」徽标与合计条用）。
    复用 plan_outstanding_rows 的同一口径（pending + 非终态订单，D7/D8 零漂移），
    只做展示与排序，不参与任何判定（D1）。"""
    wanted = set(order_ids or ())
    if not wanted:
        return {}
    out: dict[int, dict] = {}
    for r in plan_outstanding_rows():
        if r['order_id'] in wanted:
            bucket = out.setdefault(r['order_id'], {'count': 0, 'amount': 0.0})
            bucket['count'] += 1
            bucket['amount'] = round(bucket['amount'] + r['amount'], 2)
    return out


# ═══════════════════════════════════════════════════════════
# 订单多图（P15d order_images 一对多）
# ═══════════════════════════════════════════════════════════

def get_order_images(order_id: int) -> list[dict]:
    """获取订单全部图片，按 sort_order/id 升序。"""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM order_images WHERE order_id = ? ORDER BY sort_order, id",
        (order_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def add_order_image(order_id: int, image_url: str, image_path: str) -> int:
    """追加一条订单图片记录，sort_order 取当前最大值+1，返回新记录 id。"""
    conn = get_db()
    row = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 AS next FROM order_images WHERE order_id = ?",
        (order_id,)).fetchone()
    next_sort = row['next'] if row else 0
    cur = conn.execute(
        "INSERT INTO order_images (order_id, image_url, image_path, sort_order) VALUES (?, ?, ?, ?)",
        (order_id, image_url, image_path, next_sort))
    conn.commit()
    image_id = cur.lastrowid
    conn.close()
    return image_id


def get_order_image(image_id: int) -> dict | None:
    """按 id 获取单条订单图片记录。"""
    conn = get_db()
    row = conn.execute("SELECT * FROM order_images WHERE id = ?", (image_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def remove_order_image(image_id: int) -> dict | None:
    """删除一条订单图片记录，返回被删记录（供调用方清理磁盘文件）。"""
    conn = get_db()
    row = conn.execute("SELECT * FROM order_images WHERE id = ?", (image_id,)).fetchone()
    if row:
        conn.execute("DELETE FROM order_images WHERE id = ?", (image_id,))
        conn.commit()
    conn.close()
    return dict(row) if row else None


def set_image_gallery_flag(order_id: int, image_id: int, visible: int) -> bool:
    """Spec 38：设置单图画廊可见位（1=展示 / 0=隐藏）。

    order_id + image_id 双条件命中才更新（归属校验），返回是否命中行。
    """
    conn = get_db()
    cur = conn.execute(
        "UPDATE order_images SET show_in_gallery = ?"
        " WHERE id = ? AND order_id = ?",
        (visible, image_id, order_id))
    conn.commit()
    hit = cur.rowcount > 0
    conn.close()
    return hit


def repair_image_consistency() -> dict:
    """图片引用一致性自愈（P20-F14）：启动时调用，幂等。

    场景：用户绕过应用直接删 uploads 下文件，或历史脏标记残留时，
    画廊仅凭 orders 封面三列出图，会展示失效链接。此处：
    1. 删除 order_images 中文件已缺失（或 url/path 双空）的记录；
    2. 封面候选订单重算封面三列——多图表有有效记录取首图；
       无记录则仅当自身 url/path 仍指向有效目标时保留，否则清空。
    返回 {'removed_images', 'cleared_covers', 'fixed_covers'} 计数供日志。
    """
    upload_dir = os.path.join(data_dir(), 'uploads')

    def _url_file_exists(url: str) -> bool:
        if url and url.startswith('/uploads/'):
            return os.path.isfile(os.path.join(upload_dir, url[len('/uploads/'):]))
        return False

    stats = {'removed_images': 0, 'cleared_covers': 0, 'fixed_covers': 0}
    with transaction() as conn:
        # 1. 清理失效 order_images 记录（path 非空但文件缺失；或 url/path 双空）
        dead_ids, affected = [], set()
        for r in conn.execute("SELECT id, order_id, image_url, image_path FROM order_images").fetchall():
            url, path = r['image_url'] or '', r['image_path'] or ''
            if path:
                if not os.path.isfile(os.path.join(upload_dir, path)):
                    dead_ids.append(r['id'])
                    affected.add(r['order_id'])
            elif not url:
                dead_ids.append(r['id'])
                affected.add(r['order_id'])
            # path 空但 url 非空：无法校验（外链或旧数据），保留
        for iid in dead_ids:
            conn.execute("DELETE FROM order_images WHERE id = ?", (iid,))
        stats['removed_images'] = len(dead_ids)

        # 2. 封面候选订单重算（含被删记录波及的订单）
        candidates = {r['id'] for r in conn.execute(
            "SELECT id FROM orders WHERE has_image = 1 "
            "OR (image_url IS NOT NULL AND image_url != '') "
            "OR (image_path IS NOT NULL AND image_path != '')").fetchall()}
        candidates |= affected
        for oid in candidates:
            first = conn.execute(
                "SELECT image_url, image_path FROM order_images WHERE order_id = ? "
                "ORDER BY sort_order, id LIMIT 1", (oid,)).fetchone()
            if first:
                conn.execute(
                    "UPDATE orders SET image_url = ?, image_path = ?, has_image = 1 WHERE id = ?",
                    (first['image_url'], first['image_path'], oid))
                stats['fixed_covers'] += 1
                continue
            # 多图表无记录：自身封面仍指向有效目标才保留，否则清空三列
            row = conn.execute(
                "SELECT image_url, image_path FROM orders WHERE id = ?", (oid,)).fetchone()
            if not row:
                continue
            url, path = row['image_url'] or '', row['image_path'] or ''
            keep = False
            if path and os.path.isfile(os.path.join(upload_dir, path)):
                keep = True
            elif url and not url.startswith('/uploads/'):
                keep = True  # 外部链接，无法校验，信任保留
            elif _url_file_exists(url):
                keep = True
            if keep:
                # 封面有效但 has_image 标记错误的，顺手纠正
                conn.execute("UPDATE orders SET has_image = 1 WHERE id = ? AND has_image != 1", (oid,))
                continue
            conn.execute(
                "UPDATE orders SET image_url = NULL, image_path = NULL, has_image = 0 WHERE id = ?",
                (oid,))
            stats['cleared_covers'] += 1
    if stats['removed_images'] or stats['cleared_covers'] or stats['fixed_covers']:
        logger.info('repair_image_consistency: %s', stats)
    return stats


def archive_order(order_id: int, completed_at: str | None = None, is_overdue: int = 0) -> bool:
    """切换归档状态。

    归档时（is_archived 0→1）记录 completed_at：
        - completed_at 为 None 时用当前时间（区间内完成 / 提前确认“是” / 逾期确认“是”）
        - 显式传入时采用该值（逾期“旧记录导入”按预设截止日期）
    is_overdue: 归档时是否标记为逾期工作（P15b）。
    取消归档时清空 completed_at 与 is_overdue。
    """
    with transaction() as conn:
        row = conn.execute("SELECT is_archived FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row:
            new_val = 0 if row['is_archived'] else 1
            # P19-F1：内部对齐到唯一入口 set_archived；确认链传入的 completed_at/is_overdue 原样生效
            set_archived(conn, order_id, new_val == 1, completed_at=completed_at, is_overdue=is_overdue)
    return True


def _apply_days_remaining_for_rows(rows: list[dict]) -> list[dict]:
    """查询时计算 days_remaining：距 scheduled_end 的天数差。

    终态（完成/退单）和已归档订单 → None；无 scheduled_end 或解析失败 → None。
    """
    # 用模块级 date（非局部导入）：snapshot_stats 冻结补丁作用于 db.date，
    # 局部导入会绕过冻结导致快照跨天漂移（2026-10-14 修复）
    today = date.today()
    terminal = get_terminal_stages()
    for r in rows:
        stage = r.get('current_stage', '')
        if stage in terminal or r.get('is_archived'):
            r['days_remaining'] = None
            continue
        end_str = r.get('scheduled_end', '')
        if not end_str or not end_str.strip():
            r['days_remaining'] = None
            continue
        try:
            end_date = date.fromisoformat(end_str.strip()[:10])
            r['days_remaining'] = (end_date - today).days
        except (ValueError, TypeError):
            r['days_remaining'] = None
    return rows


def _refresh_ddl_for_rows(rows: list[dict]) -> list[dict]:
    """读取时刷新 DDL 状态（处理时间推移导致的逾期）"""
    terminal = get_terminal_stages()  # P19-F2：终态元数据（取代位置魔法）
    for r in rows:
        if r.get('current_stage') in terminal:
            continue  # 终态不变
        r = _auto_calc_ddl_status(r)
    return rows


def _apply_repeat_for_rows(rows: list[dict], conn=None) -> list[dict]:
    """P19-F8 复购标记查询时计算（派生视图化，取代写入时落库）。

    口径（与统计口径字典一致）：repeat_count = 同 customer_id 他单数（排除退单终态、
    排除本单）；is_repeat = 1 if repeat_count > 0 else 0；customer_id 为空 → 0/0。
    实现：批量一次 GROUP BY 查询 + Python 覆盖（与 _refresh_ddl_for_rows 同构）；
    不走 SELECT o.* + 同名列覆盖——sqlite3.Row 重复列名取第一列，会读到落库旧值。
    落库 is_repeat/repeat_count 两列暂留不删（spec 11 §7，两个版本后评估删除），
    仅作旧版本回滚兜底；本函数为全部读取路径的唯一事实来源。
    """
    if not rows:
        return rows
    own = conn is None
    if own:
        conn = get_db()
    cids = {r.get('customer_id') for r in rows if r.get('customer_id')}
    counts: dict = {}
    if cids:
        placeholders = ','.join('?' for _ in cids)
        q = (f"SELECT customer_id, COUNT(*) FROM orders "
             f"WHERE customer_id IN ({placeholders}) AND current_stage != ? "
             f"AND {alive_orders_sql()} "
             f"GROUP BY customer_id")
        for cid, cnt in conn.execute(q, [*cids, get_refund_stage()]).fetchall():
            counts[cid] = cnt
    if own:
        conn.close()
    for r in rows:
        cid = r.get('customer_id')
        cnt = counts.get(cid, 0) if cid else 0
        # counts 统计同客户非退单订单数（含本单）；本单非退单时减 1 排除本单
        if cid and not is_refund_stage(r.get('current_stage') or ''):
            cnt -= 1
        r['repeat_count'] = cnt
        r['is_repeat'] = 1 if cnt > 0 else 0
    # 查询时计算剩余天数（与复购标记同路径注入，覆盖所有读取入口）
    _apply_days_remaining_for_rows(rows)
    return rows


# ═══════════════════════════════════════════════════════════
# 查询
# ═══════════════════════════════════════════════════════════

# ── Spec 58（A15 软删除与回收站）：回收站过滤片段单一真源 ──────────────
# 语义：`orders.deleted_at IS NULL` = 未删除。所有**业务出口**（列表 / 看板 / 日历 /
# 统计 / 客户 / 画廊 / 导出 / 巡检 / 财务）必须经本函数拼过滤；治理类与单条动作类
# **显式豁免**（豁免清单见 spec-58 §4.2，豁免处均留注释说明）。
# `alias` 为 orders 表在 SQL 中的别名，空串表示该 SQL 未用别名。
#
# **老库退化（硬约束）**：库尚未升级（无 deleted_at 列）时，本函数返回**空串** ——
# 不过滤。老库里不存在软删单，不过滤即逐位回到 Spec 58 之前的行为；同时保证
# 「显式跳过迁移」的只读场景（跨版本测试 / 未升级库巡检）不崩。生产环境 init_db
# 已在启动时补列，退化分支不会出现。
_SCHEMA_PROBE_CACHE: dict[str, bool] = {}


def _orders_has_deleted_at(db_path: str | None = None) -> bool:
    """Spec 58：探测库是否已有 `orders.deleted_at` 列（按路径缓存，init 时清空）。"""
    path = db_path or DB_PATH
    cached = _SCHEMA_PROBE_CACHE.get(path)
    if cached is None:
        try:
            conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
            try:
                cols = {r[1] for r in conn.execute('PRAGMA table_info(orders)')}
            finally:
                conn.close()
            cached = 'deleted_at' in cols
        except Exception:
            # 库不可读 / 无 orders 表：不过滤（与「列不存在」同口径，绝不因此崩）
            cached = False
        _SCHEMA_PROBE_CACHE[path] = cached
    return cached


def alive_orders_sql(alias: str = '', db_path: str | None = None) -> str:
    """Spec 58：未删除订单的 WHERE 片段（单一真源）；老库（无列）→ `1=1`（恒真不过滤）。

    退化值取 `1=1` 而非空串：所有调用点都以 `AND {片段}` 形式拼接入库，
    空串会产生 `AND  AND` 语法错误；`1=1` 保持 SQL 合法且语义为「不过滤」，
    与老库没有软删单的事实一致。
    """
    if not _orders_has_deleted_at(db_path):
        return '1=1'
    col = f'{alias}.deleted_at' if alias else 'deleted_at'
    return f'{col} IS NULL'


def deleted_orders_sql(alias: str = '', db_path: str | None = None) -> str:
    """Spec 58：仅回收站订单的 WHERE 片段（回收站页 / 导出勾选「包含回收站订单」）；
    老库（无列）→ `0=1`（恒假，回收站为空 —— 老库没有软删单）。"""
    if not _orders_has_deleted_at(db_path):
        return '0=1'
    col = f'{alias}.deleted_at' if alias else 'deleted_at'
    return f'{col} IS NOT NULL'

# P13b G3 列排序：排序键公式
#   数值列直排；文本/日期列 NULL 排最后；来源/阶段/收款按注册表顺序 CASE WHEN 映射
#   已知限制：SQLite 中文按 Unicode 码点排序，不做拼音排序
_ORDER_SORT_COLUMNS = {
    'id': ('num', 'o.id'),
    'income': ('num', 'o.income'),
    'actual_received': ('num', 'o.actual_received'),
    'customer': ('text', 'c.name'),
    'project_name': ('text', 'o.project_name'),
    'commission_type': ('text', 'o.commission_type'),
    'source': ('choice', 'source', 'o.source'),
    'stage': ('choice', 'stage', 'o.current_stage'),
    'payment': ('choice', 'payment', 'o.payment_status'),
    'ddl': ('date', 'o.scheduled_end'),
    'scheduled': ('date', 'o.scheduled_start'),
}

_ORDER_SORT_DEFAULT = "o.sort_order ASC, o.scheduled_start ASC"


def _order_sort_clause(sort: str, direction: str) -> tuple:
    """构造订单 ORDER BY 子句，返回 (clause, extra_params)。"""
    if not sort or sort not in _ORDER_SORT_COLUMNS or direction not in ('asc', 'desc'):
        return _ORDER_SORT_DEFAULT, []
    spec = _ORDER_SORT_COLUMNS[sort]
    dir_sql = 'DESC' if direction == 'desc' else 'ASC'
    kind = spec[0]
    if kind == 'num':
        return f"{spec[1]} {dir_sql}, {_ORDER_SORT_DEFAULT}", []
    if kind in ('text', 'date'):
        col = spec[1]
        return f"{col} IS NULL ASC, {col} {dir_sql}, {_ORDER_SORT_DEFAULT}", []
    # choice：注册表顺序 CASE WHEN 映射，未匹配/NULL 排最后
    _, choice_type, col = spec
    choices = get_choices(choice_type)
    cases = ' '.join(f"WHEN ? THEN {i}" for i in range(len(choices)))
    expr = f"CASE {col} {cases} ELSE {len(choices)} END"
    return f"{col} IS NULL ASC, {expr} {dir_sql}, {_ORDER_SORT_DEFAULT}", list(choices)


def _order_list_base_query(filters: dict) -> tuple[str, list]:
    """Spec 61（卡 259）：订单列表与计数共用过滤条件，避免两套口径漂移。"""
    # Spec 50（卡 231）：统一查询对象（services.query.build_order_filters）取代内联拼接。
    # archived 为调用方语义（列表默认只看活跃），不进统一对象，此处单独拼接。
    where, params = _query.build_order_filters(filters)
    if filters.get('deleted_only'):
        pass  # Spec 58：回收站页语义，不叠加 is_archived 缺省
    elif filters.get('include_archived'):
        # Spec 53（卡 240）：导出「全部订单」语义，不追加 is_archived 条件。
        pass
    elif filters.get('archived') is not None:
        where.append("o.is_archived = ?")
        params.append(1 if filters['archived'] else 0)
    else:
        where.append("o.is_archived = 0")  # 默认只看活跃

    # Spec 58：软删除过滤（调用方语义，与 archived 同层）。
    if filters.get('deleted_only'):
        where.append(deleted_orders_sql('o'))
    elif not filters.get('include_deleted'):
        where.append(alive_orders_sql('o'))

    where_clause = ' AND '.join(where) if where else '1=1'
    base_sql = f"""FROM orders o
              LEFT JOIN customers c ON o.customer_id = c.id
              WHERE {where_clause}"""
    return base_sql, params


def count_orders(filters: dict | None = None) -> int:
    """Spec 61（卡 259）：按与 list_orders() 相同的过滤口径返回总数。

    显式计数不依赖结果首行携带的 `_total`，因此空结果也能得到正确总数。
    """
    base_sql, params = _order_list_base_query(filters or {})
    conn = get_db()
    try:
        row = conn.execute(f"SELECT COUNT(*) {base_sql}", params).fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def list_orders(filters: dict | None = None) -> list[dict]:
    """查询订单列表，支持多种筛选 + 分页"""
    filters = filters or {}
    base_sql, params = _order_list_base_query(filters)
    conn = get_db()

    # 分页参数（P19-F11：per_page<=0 表示全量——看板/主页本周等无分页 UI 的视图
    # 防默认 30 静默截断丢单；SQLite LIMIT -1 = 无限制）
    page = int(filters.get('page', 1))
    per_page = int(filters.get('per_page', 30))
    if per_page <= 0:
        per_page = -1
        offset = 0
    else:
        offset = (page - 1) * per_page

    # 查询总数
    count_row = conn.execute(f"SELECT COUNT(*) {base_sql}", params).fetchone()
    total = count_row[0] if count_row else 0

    # 查询当前页（P13b G3：sort/dir 三态排序，默认 sort_order ASC, scheduled_start ASC）
    order_clause, order_params = _order_sort_clause(filters.get('sort'), filters.get('dir'))
    # P15c：本周排单默认按 DDL（scheduled_end）升序，NULL 排最后（未显式指定 sort 时）
    if filters.get('week') == 'current' and not filters.get('sort'):
        order_clause, order_params = "o.scheduled_end IS NULL ASC, o.scheduled_end ASC, o.sort_order ASC", []
    sql = f"""SELECT o.*, c.name as customer_name {base_sql}
              ORDER BY {order_clause}
              LIMIT ? OFFSET ?"""
    rows = conn.execute(sql, params + order_params + [per_page, offset]).fetchall()
    result = _apply_repeat_for_rows([dict(r) for r in rows], conn=conn)  # P19-F8 查询时计算复购
    conn.close()

    result = _refresh_ddl_for_rows(result)
    # 将 total 挂在第一个结果的特殊标记上，由调用方提取
    if result:
        result[0]['_total'] = total
        result[0]['_page'] = page
        result[0]['_per_page'] = per_page
    # 空结果直接返回空列表（不再包装成假订单）
    return result


def get_orders_for_gantt() -> list[dict]:
    """时间线全量：所有带排期的订单（含已归档的已完成/退单、未开始），返回甘特图格式。

    仅要求 scheduled_start/scheduled_end 齐全（时间线条形需要起止锚点）；
    不再按 is_archived 过滤 —— 已完成/退单会静默归档，过滤会导致它们从时间线消失。
    状态维度改由前端「显示全部 / 仅进行中」开关控制。
    """
    conn = get_db()
    rows = conn.execute(f"""
        SELECT o.*, c.name as customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.id
        WHERE o.scheduled_start IS NOT NULL
          AND o.scheduled_end IS NOT NULL
          AND {alive_orders_sql('o')}
        ORDER BY o.scheduled_start ASC
    """).fetchall()
    conn.close()

    stage_progress = {name: m['progress'] for name, m in STAGE_META.items()}  # P19-F2：进度取自元数据
    stage_class = {
        'pending': 'stage-pending', 'sketch': 'stage-sketch',
        'lineart': 'stage-lineart', 'detail': 'stage-detail',
        'finish': 'stage-finish', 'completed': 'stage-completed',
        'cancelled': 'stage-cancelled'
    }

    result = []
    for r in rows:
        r = dict(r)
        _stage_code = enum_code_or_raw('stage', r['current_stage'])
        classes = [stage_class.get(_stage_code, '')]
        if _archive.is_overdue_ddl(r['ddl_status']):
            classes.append('overdue')
        if r['is_archived']:
            classes.append('archived')

        result.append({
            'id': str(r['id']),
            'name': f"{r['customer_name'] or ''}-{r['project_name']}" if r['customer_name'] else r['project_name'],
            'customer_name': r['customer_name'] or '',
            'project_name': r['project_name'] or '',
            'start': r['scheduled_start'] or '',
            'end': r['scheduled_end'] or '',
            'progress': stage_progress.get(_stage_code, 0),
            'dependencies': '',
            'custom_class': ' '.join(c for c in classes if c),
            'current_stage': enum_label('stage', r['current_stage']),
            'stage_code': _stage_code,
            'is_archived': r['is_archived'],
            # 气泡（2026-12-24）：金额用应收净额口径（与列表「金额」/详情一致）
            'income': r['income'] or 0,
            'actual_received': r['actual_received'] or 0,
        })

    return result


# 日历着色调色板
CALENDAR_PALETTES = {
    'stage': {
        'pending': '#b0b0aa', 'sketch': '#6b8eb8', 'lineart': '#5b9e9e',
        'detail': '#c49b4a', 'finish': '#8b7ec8', 'completed': '#5b9e6b',
        'cancelled': '#c4756b'
    },
    'source': {
        # Validated categorical — slots 1-4
        'mihuashi': '#2a78d6', 'bili': '#1baf7a',
        'wechat': '#eda100', 'other': '#008300'
    },
    'ddl': {
        # Status-adjacent — good/warning/critical + muted
        'normal': '#0ca30c', 'due': '#fab219',
        'overdue': '#d03b3b', 'done': '#898781'
    },
    'payment': {
        'deposit_paid': '#2a78d6', 'unpaid': '#fab219', 'settled': '#0ca30c',
        'waived': '#008300'
    },
    'commission': {
        # ≥8 categories → fold into "Other" per dataviz rule
        'cmt_001': '#2a78d6', 'cmt_002': '#1baf7a', 'cmt_003': '#eda100',
        'cmt_004': '#008300', 'cmt_005': '#4a3aa7', 'cmt_006': '#e34948',
        'cmt_007': '#e87ba4', 'cmt_008': '#eb6834'
    },
}

# 模式 → 取值字段
CALENDAR_COLOR_FIELDS = {
    'stage': 'current_stage',
    'source': 'source',
    'ddl': 'ddl_status',
    'payment': 'payment_status',
    'commission': 'commission_type',
}


# Spec 62 卡 265（T62.16）：阶段配色按 (flow_id, stage_id) 隔离，跨流程同名不串色。
def _stage_base_colors(settings: dict | None = None) -> dict:
    """stage_id → 基准色（旧键 cal_stage_* > 内置调色板 > 自定义阶段回退轮询）。

    旧键仅作迁移前回退：新键 cal_stage2_{flow}__{stage} 缺失时用它兜底，
    保证未重新配色的历史用户颜色不变。settings 可传入以避免重复读库。
    """
    if settings is None:
        settings = get_all_settings()
    base = dict(CALENDAR_PALETTES.get('stage', {}))
    idx = 0
    for f in get_stage_flows():
        for s in f.get('stages', []):
            sid = enum_code_or_raw('stage', s.get('name'))
            if not sid or sid in base:
                continue
            val = (settings.get(f'cal_stage_{sid}')
                   or settings.get(f'cal_stage_{enum_label("stage", sid)}'))
            if val:
                base[sid] = val
            else:
                base[sid] = _STAGE_FALLBACK_COLORS[idx % len(_STAGE_FALLBACK_COLORS)]
                idx += 1
    # 旧键对内置 code 的覆盖（系统阶段同样是「旧键优先于内置默认」的既有语义）
    for code in list(base):
        val = (settings.get(f'cal_stage_{code}')
               or settings.get(f'cal_stage_{enum_label("stage", code)}'))
        if val:
            base[code] = val
    return base


def get_stage_color_map(settings: dict | None = None) -> dict:
    """返回 {(flow_id, stage_id): color}。

    优先级：新键 ``cal_stage2_{flow_id}__{stage_id}`` > 基准色（旧键/内置/回退）。
    同名不同 stage_id 的阶段各自独立；同名同 stage_id 跨流程默认同色（可被新键单独覆盖）。
    """
    if settings is None:
        settings = get_all_settings()
    base = _stage_base_colors(settings)
    out = {}
    try:
        flows = _v1_flows_to_v2(get_stage_flows())
    except Exception:
        flows = []
    for f in flows:
        fid = f.get('id')
        for s in f.get('stages', []):
            sid = s.get('id')
            if not fid or not sid:
                continue
            color = settings.get(f'cal_stage2_{fid}__{sid}') or base.get(sid) or '#b0b0aa'
            out[(fid, sid)] = color
    # 出厂默认流程（无快照历史订单回退到 flow_default）：同一 stage_id 取任一流程已配
    # 新键值（首个非基准），否则基准色——保证历史订单也能用上用户配色。
    for sid in base:
        if ('flow_default', sid) in out:
            continue
        picked = None
        for (_fid2, _sid2), _c in out.items():
            if _sid2 == sid:
                picked = _c
                break
        out[('flow_default', sid)] = picked or base.get(sid) or '#b0b0aa'
    return out


def get_stage_palette_groups() -> list[dict]:
    """设置页「按阶段着色」分组数据：按流程分组，供模板渲染与多选批量改色。

    返回 ``[{flow_id, flow_name, stages: [{key, stage_id, label, value, default, kind}]}]``。
    ``key`` 即新键名 ``cal_stage2_{flow_id}__{stage_id}``。
    """
    settings = get_all_settings()
    base = _stage_base_colors()
    groups = []
    try:
        flows = _v1_flows_to_v2(get_stage_flows())
    except Exception:
        flows = []
    for f in flows:
        fid = f.get('id')
        stages = []
        for s in f.get('stages', []):
            sid = s.get('id')
            if not sid:
                continue
            key = f'cal_stage2_{fid}__{sid}'
            default_color = base.get(sid) or '#b0b0aa'
            stages.append({
                'key': key,
                'stage_id': sid,
                'label': s.get('label') or enum_label('stage', sid),
                'value': settings.get(key) or default_color,
                'default': default_color,
                'kind': s.get('kind', 'work'),
            })
        groups.append({'flow_id': fid, 'flow_name': f.get('name', ''), 'stages': stages})
    return groups


def _calendar_stage_color(order_dict, stage_map: dict, base: dict, fallback: str,
                          flows: list | None = None) -> str:
    """日历 stage 模式取色：按订单自身流程 (flow_id, stage_id) 查表，缺失回退基准色。"""
    try:
        res = _stage_flow.resolve_order_stage_flow(order_dict, flows=flows)
        fid, sid = res.get('flow_id'), res.get('current_stage_id')
    except Exception:
        fid, sid = None, None
    if fid and sid and (fid, sid) in stage_map:
        return stage_map[(fid, sid)]
    return base.get(sid) or base.get(order_dict.get('current_stage', ''), fallback)


def get_order_flow_id(order) -> str:
    """取订单当前流程 id（resolver 统一解析）；无快照回退 flow_default。"""
    return get_order_stage_context(order).get('flow_id') or 'flow_default'


def get_order_stage_context(order) -> dict:
    """统一解析订单阶段上下文（flow_id/flow_name/is_valid/current_stage_id/stages…）。

    看板卡片、阶段切换响应等需要流程名与有效性时统一走此入口，避免各自解析。
    """
    try:
        flows = _v1_flows_to_v2(get_stage_flows())
        return _stage_flow.resolve_order_stage_flow(order, flows=flows)
    except Exception as e:
        logger.error('get_order_stage_context 解析失败: %s', e)
        return {}


def get_flow_order_counts() -> dict:
    """卡 268 F3：每条流程的在办订单数 ``{flow_id: count}``（与看板同口径，只数未归档）。

    判定复用统一 resolver（本单快照 flow_id → 出厂默认回退），与看板泳道计数一致，
    避免「设置页说 3 单、看板只显示 2 单」的对不上。
    """
    counts: dict = {}
    flows = _v1_flows_to_v2(get_stage_flows())
    for fid in [f['id'] for f in flows]:
        counts[fid] = 0
    fallback = get_default_flow_id() or 'flow_default'
    for o in list_orders({'archived': False, 'per_page': 0}):
        try:
            res = _stage_flow.resolve_order_stage_flow(o, flows=flows)
            fid = res.get('flow_id') or fallback
        except Exception:
            fid = fallback
        counts[fid] = counts.get(fid, 0) + 1
    return counts


def list_flow_order_refs(flow_id: str) -> list[dict]:
    """卡 268 F3：列出归属指定流程的订单明细（只读）。

    返回 ``[{id, project_name, customer_name, stage_label, is_archived}]``，
    供设置页「阶段流程管理」按需展开，避免把全部订单一次性铺进页面。
    """
    target = (flow_id or '').strip()
    if not target:
        return []
    flows = _v1_flows_to_v2(get_stage_flows())
    labels = get_stage_label_map()
    fallback = get_default_flow_id() or 'flow_default'
    out = []
    for o in list_orders({'archived': None, 'per_page': 0}):
        try:
            res = _stage_flow.resolve_order_stage_flow(o, flows=flows)
        except Exception:
            continue
        if (res.get('flow_id') or fallback) != target:
            continue
        sid = res.get('current_stage_id') or o.get('current_stage')
        out.append({
            'id': o.get('id'),
            'project_name': o.get('project_name') or '',
            'customer_name': o.get('customer_name') or '',
            'current_stage': sid,
            'stage_label': labels.get(sid) or res.get('current_label') or enum_label('stage', sid),
            'is_archived': bool(o.get('is_archived')),
        })
    return out


def get_kanban_lanes() -> list[dict]:
    """Spec 62 卡 266（T62.17）：看板按流程分区数据。

    每个流程一条泳道，泳道内只含本流程的阶段列；订单按 resolver 解析出的
    (flow_id, current_stage_id) 归列，越界订单进 orphans（不自动推进）。
    返回 ``[{flow_id, flow_name, stages:[{stage_id,label,slug,orders}], orphans, total}]``。
    """
    orders = list_orders({'archived': False, 'per_page': 0})
    flows = _v1_flows_to_v2(get_stage_flows())
    # 卡 269：无快照订单回退到「用户设定的默认流程」（未设置时仍为出厂默认）
    default_flow = (_resolver_default_flows() or [None])[0]
    default_flow_id = (default_flow or {}).get('id') or 'flow_default'

    def _mk_stage(s):
        sid = s.get('id')
        return {'stage_id': sid, 'label': s.get('label') or enum_label('stage', sid),
                'slug': (sid or '').replace('_', '-'), 'orders': []}

    def _path_of(stages):
        """阶段路径摘要：同名流程以路径区分（Spec §3）。"""
        return ' → '.join((s.get('label') or enum_label('stage', s.get('id'))) for s in stages)

    lanes = {}
    for f in flows:
        lanes[f['id']] = {
            'flow_id': f['id'], 'flow_name': f['name'],
            'stages': [_mk_stage(s) for s in f.get('stages', [])],
            'stage_path': _path_of(f.get('stages', [])),
            'orphans': [], 'total': 0,
            # 卡 269：标记默认流程，供泳道头显示徽标（无快照订单归入此流程）
            'is_default': f['id'] == default_flow_id,
        }

    def _ensure_lane(fid, name, stages_src):
        if fid in lanes:
            return lanes[fid]
        lanes[fid] = {'flow_id': fid, 'flow_name': name,
                      'stages': [_mk_stage(s) for s in stages_src],
                      'stage_path': _path_of(stages_src),
                      'orphans': [], 'total': 0,
                      'is_default': fid == default_flow_id}
        return lanes[fid]

    for o in orders:
        try:
            res = _stage_flow.resolve_order_stage_flow(o, flows=flows)
        except Exception:
            res = {'flow_id': None, 'stages': [], 'current_stage_id': None, 'is_valid': False}
        fid = res.get('flow_id') or (default_flow or {}).get('id') or 'flow_default'
        if fid not in lanes:
            src = (default_flow or {}).get('stages') if not res.get('flow_id') else res.get('stages')
            name = (default_flow or {}).get('name') if not res.get('flow_id') else (
                (default_flow or {}).get('name') or fid)
            lane = _ensure_lane(fid, name or '默认流程', src or [])
        lane = lanes[fid]
        # 卡片上下文：快照（{name,progress} 供模板 prev/next）与流程名/有效性
        o['_stage_flow_parsed'] = [
            {'name': s.get('id'), 'progress': s.get('progress', 0)}
            for s in res.get('stages', []) if s.get('id')]
        o['_flow_name'] = lane['flow_name']
        o['_flow_is_valid'] = bool(res.get('is_valid', True))
        sid = res.get('current_stage_id')
        col = next((c for c in lane['stages'] if c['stage_id'] == sid), None)
        if col is not None:
            col['orders'].append(o)
        else:
            # 无法归入本泳道任何阶段列（当前阶段不在本流程阶段集合内）→ 进「阶段需核对」列，
            # 并显式标记无效，避免模板因 cur_idx 在快照内而漏标（快照与泳道列不一致的情形）。
            o['_flow_is_valid'] = False
            lane['orphans'].append(o)
        lane['total'] += 1
    return list(lanes.values())


def get_merged_palette(color_mode: str) -> dict:
    """#43：合并默认调色板 + 用户自定义设置（键 `cal_<mode>_<标签>`），返回 {标签: 颜色}。
    日历着色与收入页品类甜甜圈共用此一套配置（单一数据源，跳页同色）。
    Spec12：stage 模式下自动发现 stage_flows 中的自定义阶段名，未配置 cal_stage_* 时
    从固定分类色板中轮询分配，保证自定义阶段有区分度。
    """
    palette = dict(CALENDAR_PALETTES.get(color_mode, CALENDAR_PALETTES['stage']))
    prefix = f'cal_{color_mode}_'
    try:
        for k, v in get_all_settings().items():
            if k.startswith(prefix):
                palette[k[len(prefix):]] = v
    except Exception as e:
        logging.error(f'get_merged_palette 读取设置失败 (mode={color_mode}): {e}')
    # Spec12：为 stage_flows 中的自定义阶段名补充回退色
    if color_mode == 'stage':
        _auto_stage_fallback_colors(palette)
    return palette


# Spec12：自定义阶段回退色板（categorical，避免与已有 --stage-* 冲突）
_STAGE_FALLBACK_COLORS = [
    '#6366f1', '#06b6d4', '#f59e0b', '#ec4899', '#14b8a6',
    '#8b5cf6', '#f97316', '#84cc16', '#e11d48', '#0ea5e9',
]


def _auto_stage_fallback_colors(palette: dict) -> None:
    """为 stage_flows 中尚未在 palette 中出现的阶段名分配回退色。"""
    try:
        flows = get_stage_flows()
    except Exception:
        return
    idx = 0
    for flow in flows:
        for s in flow.get('stages', []):
            name = s.get('name', '')
            if name and name not in palette:
                palette[name] = _STAGE_FALLBACK_COLORS[idx % len(_STAGE_FALLBACK_COLORS)]
                idx += 1


def _calendar_filter_sql(filters: dict | None) -> tuple:
    """P13b F1 级联筛选 → (where 片段列表, params)。
    Spec 50（卡 231）：统一走 services.query.build_order_filters（与列表同源单一事实源，修复 B3）。
    枚举归一在调用方 `_calendar_filters_from_args` 经 `_normalize_enum_filters` 完成，
    故本函数仅透传 code（与旧内联归一后结果一致）。"""
    return _query.build_order_filters(filters)


def _contrast_text_color(bg_hex: str) -> str:
    """根据背景色 hex 返回对比文字色（WCAG 相对亮度公式）。

    亮底 → '#1a1a1a'（深色字），暗底 → '#fff'（白色字）。
    解析失败兑底返回 '#1a1a1a'。Spec 28 D4。
    """
    try:
        h = bg_hex.lstrip('#')
        if len(h) != 6:
            return '#1a1a1a'
        r, g, b = int(h[:2], 16) / 255, int(h[2:4], 16) / 255, int(h[4:6], 16) / 255
        # sRGB → 线性（gamma 2.2 近似）
        r_lin = r ** 2.2
        g_lin = g ** 2.2
        b_lin = b ** 2.2
        # 相对亮度
        lum = 0.2126 * r_lin + 0.7152 * g_lin + 0.0722 * b_lin
        # 白/黑对比度比值
        contrast_white = (1.0 + 0.05) / (lum + 0.05)
        contrast_black = (lum + 0.05) / (0.0 + 0.05)
        return '#fff' if contrast_white >= contrast_black else '#1a1a1a'
    except (ValueError, TypeError):
        return '#1a1a1a'


def get_orders_for_calendar(color_mode: str = 'source', filters: dict | None = None,
                            show_archived: bool = False) -> list[dict]:
    """有日期的订单，返回 FullCalendar 事件格式。
    color_mode: stage | source | ddl | payment | commission
    优先级：custom_color > settings 自定义 > 默认调色板 > 灰色
    filters: P13b F1 级联筛选（阶段/来源/类别/客户/收款状态）
    show_archived: P16d 日历归档显隐开关。False（默认）仅取 is_archived=0；
                   True 纳入已归档（已完成+退单）项目。
    """
    # 合并默认调色板 + 用户自定义设置（与收入页品类着色同源，见 get_merged_palette）
    base_palette = get_merged_palette(color_mode)
    # Spec 62 卡 265：stage 模式按订单自身 (flow_id, stage_id) 取色，同名跨流程可不同色
    stage_map = get_stage_color_map() if color_mode == 'stage' else {}
    stage_base = _stage_base_colors() if color_mode == 'stage' else {}
    stage_flows_v2 = _v1_flows_to_v2(get_stage_flows()) if color_mode == 'stage' else None

    field = CALENDAR_COLOR_FIELDS.get(color_mode, 'current_stage')
    default_color = '#b0b0aa'

    conn = get_db()
    filter_where, filter_params = _calendar_filter_sql(filters)
    extra = (' AND ' + ' AND '.join(filter_where)) if filter_where else ''
    # P16d: 默认隐藏已归档；开关开启时不限制 is_archived
    archived_where = '' if show_archived else 'o.is_archived = 0 AND '
    rows = conn.execute(f"""
        SELECT o.*, c.name as customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.id
        WHERE {archived_where}o.scheduled_start IS NOT NULL
          AND {alive_orders_sql('o')}{extra}
        ORDER BY o.scheduled_start ASC
    """, filter_params).fetchall()
    conn.close()

    result = []
    for r in rows:
        r = dict(r)
        end = r['scheduled_end'] or r['scheduled_start']
        if end and 'T' not in str(end):
            # 纯日期格式：FullCalendar 全天事件 end +1 天（exclusive）
            from datetime import datetime as dt
            try:
                end_dt = dt.strptime(end, '%Y-%m-%d')
                end = (end_dt + timedelta(days=1)).strftime('%Y-%m-%d')
            except (ValueError, TypeError):
                pass
        # datetime 格式（含 T）：FullCalendar 定时事件，end 直接使用原始值

        # 颜色优先级：custom_color > (stage: 流程+阶段 > 基准色) / (其他: settings palette) > default
        if r.get('custom_color'):
            color = r['custom_color']
        elif color_mode == 'stage':
            color = _calendar_stage_color(r, stage_map, stage_base, default_color, stage_flows_v2)
        else:
            color = base_palette.get(r.get(field, ''), default_color)

        result.append({
            'id': str(r['id']),
            'title': f"{r['customer_name'] or ''}-{r['project_name']}" if r['customer_name'] else r['project_name'],
            'start': r['scheduled_start'],
            'end': end,
            'backgroundColor': color,
            'textColor': _contrast_text_color(color),
            'borderColor': color,
            'extendedProps': {
                'customer_name': r['customer_name'],
                'stage': enum_label('stage', r['current_stage']),
                'source': choice_label('source', r['source']) if r['source'] else r['source'],
                'ddl': enum_label('ddl', r['ddl_status']),
                'payment': enum_label('payment', r['payment_status']),
                'commission': choice_label('commission_type', r['commission_type']) if r['commission_type'] else r['commission_type'],
                'stage_code': enum_code_or_raw('stage', r['current_stage']),
                'source_code': resolve_choice_code('source', r['source']) or r['source'],
                'ddl_code': enum_code_or_raw('ddl', r['ddl_status']),
                'payment_code': enum_code_or_raw('payment', r['payment_status']),
                'commission_code': resolve_choice_code('commission_type', r['commission_type']) or r['commission_type'],
                'income': r['income'],
                'overdue': _archive.is_overdue_ddl(r['ddl_status']),
                'custom_color': r.get('custom_color'),
                'color_mode': color_mode,
            }
        })
    return result


def set_order_custom_color(order_id: int, color: str | None) -> bool:
    """设置订单的自定义颜色（空字符串 = 清除）"""
    conn = get_db()
    conn.execute("UPDATE orders SET custom_color = ?, updated_at = datetime('now','localtime') WHERE id = ?",
                 (color if color else None, order_id))
    conn.commit()
    conn.close()
    return True


def get_unscheduled_orders(filters: dict | None = None, show_archived: bool = False) -> list[dict]:
    """scheduled_start IS NULL 的订单（P13b F1：支持级联筛选）

    show_archived: P16d 与日历归档开关同步。False（默认）仅取 is_archived=0；
                   True 纳入已归档的未排期项。
    """
    conn = get_db()
    filter_where, filter_params = _calendar_filter_sql(filters)
    extra = (' AND ' + ' AND '.join(filter_where)) if filter_where else ''
    archived_where = '' if show_archived else 'o.is_archived = 0 AND '
    rows = conn.execute(f"""
        SELECT o.*, c.name as customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.id
        WHERE {archived_where}o.scheduled_start IS NULL
          AND {alive_orders_sql('o')}{extra}
        ORDER BY o.sort_order ASC, o.created_at DESC
    """, filter_params).fetchall()
    conn.close()
    return _apply_days_remaining_for_rows([dict(r) for r in rows])


def get_overdue_orders() -> list[dict]:
    """逾期订单列表 — P19-F3 起改调口径字典 metric_overdue_orders（卡片/明细同源）"""
    return metric_overdue_orders()


def get_all_orders(include_deleted: bool = False) -> list[dict]:
    """全部订单（含已归档）+ 客户名，按 sort_order、id 排序，供导出用。

    不复用 list_orders：后者默认只取活跃订单（archived=0），且对非终态订单
    做 _refresh_ddl_for_rows 内存改写 ddl_status；导出快照需取库内原值、含归档。
    复购标记查询时计算（P19-F8），不落库旧值。

    Spec 58：`include_deleted=False`（缺省）排除回收站订单 —— 导出默认不含已删单
    （口径 4）；导出弹窗勾选「包含回收站订单」时传 True。
    """
    conn = get_db()
    alive = '' if include_deleted else f"WHERE {alive_orders_sql('o')}"
    rows = conn.execute(f"""
        SELECT o.*, c.name as customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.id
        {alive}
        ORDER BY o.sort_order ASC, o.id ASC
    """).fetchall()
    result = _apply_repeat_for_rows([dict(r) for r in rows], conn=conn)
    conn.close()
    return result


def list_feed_orders() -> list[dict]:
    """Spec20 日历订阅：未归档订单（含客户名），供 _build_ics() 生成 VEVENT。

    D6 口径：仅 is_archived=0；归档/删除 → 自动从订阅消失。
    不做 DDL 刷新/复购计算等读时加工——feed 只需库内原值。
    """
    conn = get_db()
    rows = conn.execute(f"""
        SELECT o.id, o.project_name, o.source, o.current_stage, o.actual_received,
               o.scheduled_start, o.scheduled_end, o.page_deadline,
               o.notes, o.updated_at, c.name AS customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.id
        WHERE o.is_archived = 0
          AND {alive_orders_sql('o')}
        ORDER BY o.id ASC
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def list_gallery_page(filters: dict | None = None, offset: int = 0, limit: int = 24) -> tuple[list[dict], int]:
    """画廊逐组分页查询（Spec 38）：返回 (当前批次, 总数)，**每张图一个卡片**。

    筛选参数：stage / source / customer（客户名称）/ type（类别），仍为订单级
    （JOIN orders/customers 后过滤）。仅 show_in_gallery=1 的图出卡，
    排序 gi.id DESC（新图在前）；total 为逐图口径。
    """
    # P20-F14 守卫延续：url 为空的脏行必然破图，不出卡
    # Spec 58：画廊不显示回收站订单的作品图（口径 5：关联数据随订单隐藏）
    where = ["gi.show_in_gallery = 1",
             "(gi.image_url IS NOT NULL AND gi.image_url != '')",
             alive_orders_sql('o')]
    params: list = []
    if filters:
        if filters.get('stage'):
            where.append("o.current_stage = ?")
            params.append(filters['stage'])
        if filters.get('source'):
            where.append("o.source = ?")
            params.append(filters['source'])
        if filters.get('customer'):
            where.append("c.name = ?")
            params.append(filters['customer'])
        if filters.get('type'):
            where.append("o.commission_type = ?")
            params.append(filters['type'])
    where_sql = " AND ".join(where)
    from_sql = f"""FROM order_images gi
            JOIN orders o ON gi.order_id = o.id
            LEFT JOIN customers c ON o.customer_id = c.id
            WHERE {where_sql}"""
    conn = get_db()
    total = conn.execute(f"SELECT COUNT(*) {from_sql}", params).fetchone()[0]
    rows = conn.execute(
        f"""SELECT gi.id AS image_id, o.id, o.project_name, o.current_stage,
                   o.source, o.commission_type, o.income,
                   gi.image_url, gi.image_path, c.name AS customer_name
            {from_sql}
            ORDER BY gi.id DESC
            LIMIT ? OFFSET ?""",
        params + [limit, offset]
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows], total


# ═══════════════════════════════════════════════════════════
# 批量操作
# ═══════════════════════════════════════════════════════════


def update_stage(order_id: int, new_stage: str, conn=None) -> bool:
    """更新订单阶段（P19-F5：不再绕道 update_order；读+DDL 重算+条件归档 单事务，拖拽 ≤2 连接）。

    阶段变化不改金额/客户，无需 recalc 客户统计；归档经管线内部唯一入口。
    Spec 49：`conn=` 复用外部事务（看板完成动作「先收款后切阶段」须同事务）；
    不传则自开事务，行为不变（既有唯一调用点 update_order_stage 路由不传）。
    """
    own = conn is None
    with (transaction() if own else nullcontext(conn)) as c:
        row = c.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not row:
            return False
        data = dict(row)
        data['current_stage'] = new_stage
        data = _auto_calc_ddl_status(data)  # DDL + 「终态+已结算/免收」自动归档
        c.execute(
            """UPDATE orders SET current_stage = ?, ddl_status = ?, is_archived = ?,
               completed_at = ?, is_overdue = ?, updated_at = datetime('now','localtime')
               WHERE id = ?""",
            (new_stage, data.get('ddl_status'), int(data.get('is_archived') or 0),
             data.get('completed_at'), int(data.get('is_overdue') or 0), order_id))
    return True


def complete_order(order_id: int, also_received: bool) -> tuple:
    """看板完成动作（Spec 49 / D10）：单事务内完成「可选收款 + 阶段切换」。

    顺序固定**先收款、后切阶段**：
    ① 收款（also_received=True 时）—— 动作决策经 services/payment.py 纯函数
       `complete_receipt_plan`（不在此重写口径）：
       · payment：经 `add_payment` 生成差额流水（Σ ≤ 净额上限天然一致；
         A5 收齐自动结算在 add_payment 内触发， waived/debt 人工态不被改写——D5）；
       · settle：经 `update_order` 直接置 settled（整单依 Spec 26 决策 4 不产生流水；
         分期已收齐/0 元单无款可补）；
       · none：已结算单跳过。
    ② 阶段切换 —— `update_stage(conn=)` 同事务；终态 + 已结算/免收经
       `_auto_calc_ddl_status` 唯一入口自动归档（不新增归档路径）。

    先收款后切阶段的理由：收款失败（超额/笔数上限/订单不存在）时阶段尚未改动，
    整单回滚，绝不留下「阶段已改但款未记」的半途状态。

    Args:
        order_id: 订单 ID。
        also_received: 是否同时标记已收款（看板「已完成同时已收款」勾选）。

    Returns:
        (True, '') / (False, 原因)。全部 (False, ...) 返回点均在本事务发生任何写入之前
        （add_payment 先校验后写；update_stage 对刚读到的订单必成功），故无半成品提交。
    """
    with transaction() as conn:
        order = get_order(order_id, conn=conn)
        if not order:
            return (False, '订单不存在')
        if also_received:
            received = get_received_amount(order_id, conn=conn)
            plan = _payment.complete_receipt_plan(dict(order), received)
            if plan['action'] == 'payment':
                ok, err = add_payment(
                    order_id,
                    {'amount': plan['amount'], 'paid_at': date.today().isoformat(),
                     'note': '看板完成动作自动生成'},
                    conn=conn)
                if not ok:
                    return (False, err)
            elif plan['action'] == 'settle':
                ok, err = update_order(
                    order_id, {'payment_status': 'settled'}, conn=conn)
                if not ok:
                    return (False, err)
            # 'none'：已结算单，无收款动作
        if not update_stage(order_id, 'completed', conn=conn):
            return (False, '订单不存在')
    return (True, '')


def reschedule_order(order_id: int, start: str, end: str,
                     reason: str = None, breach_party: str = None) -> bool:
    """更新订单排期（P19-F5：日期+DDL 重算单事务；不触发归档字段，保持旧语义）。

    Spec 48 阶段 2（D9 改期全留痕）：**先留痕后改值** —— 在同一事务内先写
    `order_reschedules`（原期限 / 新期限 / 原因 / 违约方向），再更新 `orders.scheduled_*`。
    留痕失败即整体回滚，杜绝「期限已改但无留痕」的半途状态。

    仅在**原期限与新期限均非空且不同**时留痕（清空调度或期限未变不产生噪音记录）。
    `reason` / `breach_party` 可空（事后由详情页补充亦可）。
    """
    with transaction() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not row:
            return False
        data = dict(row)
        old_end = data.get('scheduled_end')
        # ── 先留痕（D9）──
        if old_end and end and str(old_end) != str(end):
            ok, _ = add_reschedule(order_id, old_end, end,
                                   reason=reason, breach_party=breach_party, conn=conn)
            if not ok:      # 留痕失败 → 中止改期（回滚，不改值）
                return False
        # ── 后改值 ──
        data['scheduled_start'] = start
        data['scheduled_end'] = end
        data = _auto_calc_ddl_status(data)
        conn.execute(
            """UPDATE orders SET scheduled_start = ?, scheduled_end = ?, ddl_status = ?,
               updated_at = datetime('now','localtime') WHERE id = ?""",
            (start, end, data.get('ddl_status'), order_id))
    return True


# ═══════════════════════════════════════════════════════════
# 批量操作（P19-F5：逐条多事务 → 整批单事务）
# ═══════════════════════════════════════════════════════════

def batch_update_stage(order_ids: list[int], new_stage: str) -> dict:
    """批量改阶段（Spec12 快照内校验）：整批单事务，每单走 DDL+条件归档管线。

    返回 dict：
    - count: 成功数
    - skipped: 跳过数（该单快照不含目标阶段且非退单）
    - skip_ids: 被跳过的订单 ID 列表（供 Toast 提示）
    """
    count, skipped, skip_ids = 0, 0, []
    refund = get_refund_stage()
    with transaction() as conn:
        for oid in order_ids:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
            if not row:
                continue
            # Spec12：本单快照 + 退单 才允许；快照外阶段跳过并记录
            allowed = set(get_order_stage_names(dict(row))) | {refund}
            if new_stage not in allowed:
                skipped += 1
                skip_ids.append(oid)
                continue
            data = dict(row)
            data['current_stage'] = new_stage
            data = _auto_calc_ddl_status(data)
            conn.execute(
                """UPDATE orders SET current_stage = ?, ddl_status = ?, is_archived = ?,
                   completed_at = ?, is_overdue = ?, updated_at = datetime('now','localtime')
                   WHERE id = ?""",
                (new_stage, data.get('ddl_status'), int(data.get('is_archived') or 0),
                 data.get('completed_at'), int(data.get('is_overdue') or 0), oid))
            count += 1
    return {'count': count, 'skipped': skipped, 'skip_ids': skip_ids}


def batch_update_flow(order_ids: list[int], flow_id: str) -> dict:
    """卡 268 F4：批量改流程——整批单事务，重写本单 v2 快照并保证阶段合法。

    规则：
    - 目标流程必须存在（否则 ValueError，零写入）；
    - 当前阶段仍属于目标流程 → 保留原阶段；否则重置为该流程首阶段（待开始）；
    - 退单为独立终态，一律保留，不当成「越界阶段」重置。
    返回 ``{'count', 'reset'}``（reset = 阶段被重置的订单数，供 Toast 提示）。
    """
    flows = _v1_flows_to_v2(get_stage_flows())
    # 卡 270：__default__ / 空串 = 改回默认流程 → 清空本单快照，交给 resolver 回退
    # （用户设定过默认流程则回该流程，否则出厂默认）。阶段在新流程内保留，否则重置。
    to_default = flow_id in ('', '__default__')
    if to_default:
        target = (_resolver_default_flows() or [None])[0]
        if target is None:
            raise ValueError('默认流程不可用')
        snapshot = None
    else:
        target = next((f for f in flows if f.get('id') == flow_id), None)
        if target is None:
            raise ValueError('目标流程不存在或已删除')
        snapshot = json.dumps({'version': 2, 'flow_id': flow_id,
                               'stages': [{'id': s['id'], 'progress': s.get('progress', 0)}
                                          for s in target.get('stages', [])]}, ensure_ascii=False)
    stage_list = [s for s in target.get('stages', []) if s.get('id')]
    if not stage_list:
        raise ValueError('目标流程没有可用阶段')
    stage_ids = {s['id'] for s in stage_list}
    first_stage = stage_list[0]['id']
    refund = get_refund_stage()
    count, reset = 0, 0
    with transaction() as conn:
        for oid in order_ids:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
            if not row:
                continue
            data = dict(row)
            cur = enum_code_or_raw('stage', data.get('current_stage'))
            if cur == refund:
                new_stage = cur
            elif cur in stage_ids:
                new_stage = cur
            else:
                new_stage = first_stage
                reset += 1
            data['current_stage'] = new_stage
            data['stage_flow'] = snapshot
            data = _auto_calc_ddl_status(data)
            conn.execute(
                """UPDATE orders SET current_stage = ?, stage_flow = ?, ddl_status = ?,
                   is_archived = ?, completed_at = ?, is_overdue = ?,
                   updated_at = datetime('now','localtime') WHERE id = ?""",
                (new_stage, snapshot, data.get('ddl_status'), int(data.get('is_archived') or 0),
                 data.get('completed_at'), int(data.get('is_overdue') or 0), oid))
            count += 1
    return {'count': count, 'reset': reset,
            'to_default': to_default,
            'flow_name': target.get('name', '')}


def batch_set_archived(order_ids: list[int], archived: bool) -> int:
    """批量归档/取消归档：整批单事务，全部经 set_archived 唯一入口。"""
    count = 0
    with transaction() as conn:
        for oid in order_ids:
            row = conn.execute("SELECT id FROM orders WHERE id = ?", (oid,)).fetchone()
            if not row:
                continue
            set_archived(conn, oid, archived)
            count += 1
    return count


def batch_update_field(order_ids: list[int], updates: dict) -> int:
    """批量字段更新（source/payment_status/ddl_status/is_commercial）：整批单事务。

    每单走单管线（merge→financials→ddl/archive→UPDATE），客户集去重 recalc。"""
    keys = set(updates.keys())
    needs_financials = bool(_MONEY_FIELDS & keys)
    needs_ddl = bool(_DDL_TRIGGER_FIELDS & keys) or needs_financials
    count = 0
    cids = set()
    with transaction() as conn:
        for oid in order_ids:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
            if not row:
                continue
            merged = {**dict(row), **updates}
            if needs_financials:
                merged = _calc_financials(merged, conn=conn)
            if needs_ddl:
                merged = _auto_calc_ddl_status(merged)
            payload = {
                'ddl_status': merged.get('ddl_status'),
                'income': float(merged.get('income') or 0),
                'platform_fee': float(merged.get('platform_fee') or 0),
                'actual_received': float(merged.get('actual_received') or 0),
            }
            for k, v in updates.items():
                payload[k] = v
            if int(merged.get('is_archived') or 0) == 1:
                payload['is_archived'] = 1
                payload['completed_at'] = merged.get('completed_at')
                payload['is_overdue'] = int(merged.get('is_overdue') or 0)
            set_clause = ', '.join([f"{k} = ?" for k in payload.keys()])
            conn.execute(
                f"UPDATE orders SET {set_clause}, updated_at = datetime('now','localtime') WHERE id = ?",
                list(payload.values()) + [oid])
            if row['customer_id']:
                cids.add(row['customer_id'])
            count += 1
        for cid in cids:
            recalc_customer_stats(cid, conn=conn)
    return count


def batch_delete_orders(order_ids: list[int], reason: str = '') -> int:
    """Spec 58：批量软删除（语义同 `delete_order`；整批单事务，客户集去重 recalc）。"""
    count = 0
    cids = set()
    with transaction() as conn:
        for oid in order_ids:
            row = conn.execute("SELECT customer_id FROM orders WHERE id = ? AND "
                               + alive_orders_sql(), (oid,)).fetchone()
            if not row:
                continue
            conn.execute(
                "UPDATE orders SET deleted_at = datetime('now','localtime'), "
                "delete_reason = ?, updated_at = datetime('now','localtime') WHERE id = ?",
                (reason or None, oid))
            if row['customer_id']:
                cids.add(row['customer_id'])
            count += 1
        for cid in cids:
            recalc_customer_stats(cid, conn=conn)
    return count


def restore_order(order_id: int) -> bool:
    """Spec 58 阶段 2：从回收站恢复订单（清除 `deleted_at` / `delete_reason` 标记）。

    口径 1：恢复后该单重新计入全部业务出口与客户历史收入（此处触发
    `recalc_customer_stats` 重算）。关联数据（流水 / 计划 / 费用调整 / 改期 /
    图片）在软删除期间从未被物理清理，恢复即完全还原。

    返回 False = 订单不存在或不在回收站（重复恢复幂等）。
    """
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id FROM orders WHERE id = ? AND " + deleted_orders_sql(),
            (order_id,)
        ).fetchone()
        if not row:
            return False
        conn.execute(
            "UPDATE orders SET deleted_at = NULL, delete_reason = NULL, "
            "updated_at = datetime('now','localtime') WHERE id = ?",
            (order_id,))
        if row and row['customer_id']:
            recalc_customer_stats(row['customer_id'], conn=conn)
    return True


def batch_restore_orders(order_ids: list[int]) -> int:
    """Spec 58 阶段 2：批量恢复（语义同 `restore_order`；整批单事务，客户集去重 recalc）。"""
    count = 0
    cids = set()
    with transaction() as conn:
        for oid in order_ids:
            row = conn.execute("SELECT customer_id FROM orders WHERE id = ? AND "
                               + deleted_orders_sql(), (oid,)).fetchone()
            if not row:
                continue
            conn.execute(
                "UPDATE orders SET deleted_at = NULL, delete_reason = NULL, "
                "updated_at = datetime('now','localtime') WHERE id = ?",
                (oid,))
            if row['customer_id']:
                cids.add(row['customer_id'])
            count += 1
        for cid in cids:
            recalc_customer_stats(cid, conn=conn)
    return count


def count_recycle_bin() -> int:
    """回收站订单数（列表页导航徽标用）。

    老库（无 `deleted_at` 列）经 `deleted_orders_sql()` 退化为 `0=1`，返回 0。
    """
    conn = get_db()
    try:
        return conn.execute(
            f"SELECT COUNT(*) FROM orders WHERE {deleted_orders_sql()}"
        ).fetchone()[0]
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════
# Spec 58 阶段 3：彻底删除（purge）+ 回收站保留天数 + 到期自动清理
# ═══════════════════════════════════════════════════════

# 与 orders 存在外键关联的明细表（全部 ON DELETE CASCADE；此处显式删除为双保险：
# 防止老库/异常连接未开 PRAGMA foreign_keys 时留下孤儿行）。
# `order_fee_adjustment_plans` 无 order_id 列，按 adjustment_id 子查询单独清理（见下）。
_ORDER_CHILD_TABLES = (
    'order_fee_adjustments',
    'order_reschedules',
    'order_payment_plans',
    'order_payments',
    'order_images',
)


def _purge_order_children(conn, order_id: int) -> None:
    """物理清理订单全部关联数据（purge_order / batch_purge_orders 共用）。

    顺序：先按 adjustment_id 子查询清差额并入留痕（该表无 order_id 列，且外键指向
    adjustments/plans），再清五张有 order_id 列的明细表。显式删除 + FK 级联双保险。
    """
    conn.execute(
        "DELETE FROM order_fee_adjustment_plans WHERE adjustment_id IN "
        "(SELECT id FROM order_fee_adjustments WHERE order_id = ?)", (order_id,))
    for tbl in _ORDER_CHILD_TABLES:
        conn.execute(f"DELETE FROM {tbl} WHERE order_id = ?", (order_id,))


def get_recycle_bin_retention_days() -> int:
    """回收站保留天数（0 = 永久保留，仅手动清除）。

    缺失 / 非数字 / 负数一律回退 0（保守侧：宁可永久保留也不误删）。
    写入侧校验在 `app.save_settings`（与 workday_hours 同式：非法丢弃保留原值）。
    """
    raw = (get_all_settings().get('recycle_bin_retention_days') or '').strip()
    try:
        days = int(float(raw))
    except (TypeError, ValueError):
        return 0
    return days if days > 0 else 0


def purge_order(order_id: int) -> bool:
    """Spec 58 阶段 3：彻底删除订单（物理删除，**不可恢复**）。

    口径见 spec-58 §3：入口仅在回收站内（`deleted_at` 非空），二次确认在前端。
    关联数据（收款流水 / 收款计划 / 费用调整 / 改期历史 / 差额并入留痕 / 图片记录）
    一并物理清理；磁盘图片文件由 app 层负责（`UPLOAD_DIR` 导入期常量，测试隔离
    要求 db 层不碰磁盘）。客户统计触发重算（口径 1：purge 后历史同样不含该单）。

    返回 False = 订单不存在或不在回收站（活跃订单须先进回收站再彻底删除）。
    """
    with transaction() as conn:
        row = conn.execute(
            "SELECT customer_id FROM orders WHERE id = ? AND " + deleted_orders_sql(),
            (order_id,)
        ).fetchone()
        if not row:
            return False
        _purge_order_children(conn, order_id)
        conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
        if row and row['customer_id']:
            recalc_customer_stats(row['customer_id'], conn=conn)
    logger.info('Spec58 purge_order: 订单 #%s 已彻底删除（关联数据一并物理清理）', order_id)
    return True


def batch_purge_orders(order_ids: list[int]) -> int:
    """Spec 58 阶段 3：批量彻底删除（语义同 `purge_order`；整批单事务，客户集去重 recalc）。

    仅回收站内订单计入成功条数；活跃/不存在 id 静默跳过。
    """
    count = 0
    cids = set()
    with transaction() as conn:
        for oid in order_ids:
            row = conn.execute(
                "SELECT customer_id FROM orders WHERE id = ? AND " + deleted_orders_sql(),
                (oid,)
            ).fetchone()
            if not row:
                continue
            _purge_order_children(conn, oid)
            conn.execute("DELETE FROM orders WHERE id = ?", (oid,))
            if row and row['customer_id']:
                cids.add(row['customer_id'])
            count += 1
        for cid in cids:
            recalc_customer_stats(cid, conn=conn)
    if count:
        logger.info('Spec58 batch_purge_orders: 彻底删除 %d 单（ids=%s）', count, order_ids)
    return count


def list_expired_recycle_bin(retention_days: int | None = None) -> list[int]:
    """超过保留天数的回收站订单 id 列表（到期自动清理的取数，不删除）。

    `retention_days=None` 时读设置；≤0（永久保留）→ 空列表。
    老库（无 `deleted_at` 列）→ 空列表（老库没有软删单可言）。
    """
    if retention_days is None:
        retention_days = get_recycle_bin_retention_days()
    if retention_days <= 0:
        return []
    if not _orders_has_deleted_at():
        return []
    # deleted_at 与 cutoff 同为 'YYYY-MM-DD HH:MM:SS' 定长格式，字符串比较等价时间比较
    cutoff = (datetime.now() - timedelta(days=retention_days)).strftime('%Y-%m-%d %H:%M:%S')
    conn = get_db()
    try:
        rows = conn.execute(
            f"SELECT id FROM orders WHERE {deleted_orders_sql()} "
            f"AND deleted_at IS NOT NULL AND deleted_at < ?",
            (cutoff,)
        ).fetchall()
    finally:
        conn.close()
    return [r['id'] for r in rows]


def purge_expired_recycle_bin(retention_days: int | None = None) -> list[int]:
    """Spec 58 阶段 3：回收站到期自动清理（启动期调用，落日志）。

    逐单走 `purge_order`（单事务 + 客户统计重算）；返回被彻底删除的订单 id 列表
    （app 层据此清理磁盘图片目录并记汇总日志）。≤0 天 = 不自动清理。
    """
    expired = list_expired_recycle_bin(retention_days)
    purged = []
    for oid in expired:
        if purge_order(oid):
            purged.append(oid)
    if purged:
        logger.info('Spec58 purge_expired_recycle_bin: 到期自动彻底删除 %d 单（ids=%s，保留 %s 天）',
                    len(purged), purged, retention_days if retention_days is not None
                    else get_recycle_bin_retention_days())
    return purged


def batch_recompute_orders(order_ids: list[int], bump_updated_at: bool = True) -> int:
    """批量重算（P17a）：整批单事务，每单走 recompute 管线。

    Args:
        order_ids: 需重算的订单 id 列表。
        bump_updated_at: 见 `_derived_fields`；升级路径传 False（Spec 43 D11）。
    """
    count = 0
    cids = set()
    with transaction() as conn:
        for oid in order_ids:
            existing = get_order(oid, conn=conn)
            if not existing:
                continue
            data = dict(existing)
            data = _calc_financials(data, conn=conn)
            data = _auto_calc_ddl_status(data)
            # Spec 41 A2：与单条重算共用同一派生字段实现（原实现漏 discounted_income）
            derived = _derived_fields(data, bump_updated_at=bump_updated_at)
            set_clause = ', '.join([f"{k} = ?" for k in derived.keys()])
            conn.execute(f"UPDATE orders SET {set_clause} WHERE id = ?",
                         list(derived.values()) + [oid])
            # Spec 41 触点 e：同单条重算，批量重算后统一重判
            _payment.recalc_payment_state(oid, conn)
            if existing.get('customer_id'):
                cids.add(existing['customer_id'])
            count += 1
        for cid in cids:
            recalc_customer_stats(cid, conn=conn)
    return count


# ═══════════════════════════════════════════════════════════
# 统计
# ═══════════════════════════════════════════════════════════

def _shift_months(d: date, months: int) -> date:
    """日期按月平移（天数钳制到目标月月末）"""
    import calendar
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _pct_change(cur: float, prev: float) -> int:
    """环比百分比：prev 为 0 时，cur>0 记 100，否则记 0"""
    if prev and prev > 0:
        return round((cur - prev) / prev * 100)
    return 100 if cur > 0 else 0


# 预设范围 → 环比平移月数 / 对比文案
_PRESET_SHIFT = {'month': (-1, 'vs 上月'), 'quarter': (-3, 'vs 上季度'), 'year': (-12, 'vs 去年')}
_PRESET_LABEL = {'month': '本月', 'quarter': '本季度', 'year': '本年', 'all': '全部', 'custom': '自定义'}


# ═══════════════════════════════════════════════════════════
# 统计口径字典（P19-F3）— 每个统计指标全库唯一定义，主页/看板/客户页同源调用
# ═══════════════════════════════════════════════════════════
#
# 统一口径（主页与收入看板一致）：
#   所有收入/完成统计统一按「排期月份」（scheduled_end）归属。
# 规则：
#   - 金额字段一律 actual_received（净额）；毛额 income 仅在品类分布分列并标注「毛」。
#   - 已实现收入/完成数：is_archived=1 且 终态=完成（非退单），按 scheduled_end 归属。
#   - 活跃/预计/逾期：is_archived=0 且 非终态。
#   - 客户 total_spent：仅统计已归档+已完成+已结算订单 SUM(actual_received)（排除进行中、未收款、退单）；
#     实际计算见 `recalc_customer_stats`（db.py:9597），页面明示。
#   - 复购标记（派生视图，P19-F8）：repeat_count=同 customer_id 他单数（排除退单终态、排除本单），
#     is_repeat=(repeat_count>0)；查询时计算（_apply_repeat_for_rows），落库两列暂留仅作回滚兜底。

def _metric_conn(conn):
    """内部：传入连接则复用，否则自建。返回 (conn, should_close)。"""
    return (conn, False) if conn is not None else (get_db(), True)


def _safe_iso(s):
    """P19-F6 内部容错：任意输入 → date；空/非法 → None（不抛异常，杜绝 500）。"""
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def _period_end_date(preset: str, today_d: date) -> date:
    """返回预设周期的末日：month→月末, quarter→季末, year→年末；其余回落到今天。"""
    import calendar
    if preset == 'month':
        return date(today_d.year, today_d.month, calendar.monthrange(today_d.year, today_d.month)[1])
    elif preset == 'quarter':
        q_end_month = (today_d.month - 1) // 3 * 3 + 3
        return date(today_d.year, q_end_month, calendar.monthrange(today_d.year, q_end_month)[1])
    elif preset == 'year':
        return date(today_d.year, 12, 31)
    return today_d


def _in_range_sql(date_expr: str, start, end, params: list) -> str:
    """「date_expr 落在 [start, end]」SQL 片段（end 按次日开区间）；start/end 为 None 不限。"""
    conds = [f"{date_expr} IS NOT NULL"]
    if start:
        conds.append(f"{date_expr} >= ?")
        params.append(str(start)[:10])
    if end:
        end_d = _safe_iso(end)
        if end_d:  # 非法日期容错：跳过上限条件（路由层已拦，双层防护）
            end_next = (end_d + timedelta(days=1)).isoformat()
            conds.append(f"{date_expr} < ?")
            params.append(end_next)
    return ' AND '.join(conds)


def _sched_overlap_sql(start, end, params: list) -> str:
    """「排期与 [start, end] 有交集」SQL 片段；start/end 为 None → 1=1（不限）。"""
    conds = []
    if end:
        conds.append("scheduled_start <= ?")
        params.append(str(end)[:10])
    if start:
        conds.append("(scheduled_end >= ? OR scheduled_end IS NULL)")
        params.append(str(start)[:10])
    return ' AND '.join(conds) if conds else "1=1"


def _overdue_where(alias: str = '') -> tuple:
    """逾期 WHERE 片段 + 参数（逾期卡片与明细同源的唯一出处）。

    口径：is_archived=0 且 非终态 且 scheduled_end<today（全时间，不随范围变化）。

    Spec 47（A03-4）：本 helper 保留在 db.py（页面层 get_stats_detail 与 services.stats
    的 metric_overdue_* 共用），并作为只读依赖注册进 `_stats`；`date.today()` 取模块级
    `date`，与冻结补丁 `monkeypatch.setattr(db, 'date', ...)` 天然兼容。
    """
    p = f"{alias}." if alias else ''
    # Spec 58：回收站订单不计入逾期（口径 1：删除 = 该单不算）；老库无该列时
    # alive 片段退化为恒真 `1=1`（不过滤），保证未升级库巡检不崩。
    alive = alive_orders_sql(alias)
    sql = (f"{p}is_archived = 0 AND {p}scheduled_end < ? "
           f"AND {p}current_stage NOT IN (?, ?) AND {alive}")
    return sql, [date.today().isoformat(), get_done_stage(), get_refund_stage()]


# Spec 47（A03-4）：7 个 metric_* 统计口径已迁 services/stats.py（原样迁入，规则逻辑零改动）；
# 本处仅保留转发壳——db.py 内部调用点与外部/tests 继续走 db.metric_* 公开名。
def metric_active_count(start=None, end=None, conn=None) -> int:
    """转发壳：唯一事实源在 services.stats.metric_active_count（Spec 47 / A03-4）。"""
    return _stats.metric_active_count(start=start, end=end, conn=conn)


def metric_realized_income(start=None, end=None, conn=None) -> float:
    """转发壳：唯一事实源在 services.stats.metric_realized_income（Spec 47 / A03-4）。"""
    return _stats.metric_realized_income(start=start, end=end, conn=conn)


def metric_completed_count(start=None, end=None, conn=None) -> int:
    """转发壳：唯一事实源在 services.stats.metric_completed_count（Spec 47 / A03-4）。"""
    return _stats.metric_completed_count(start=start, end=end, conn=conn)


def metric_expected_income(start=None, end=None, conn=None) -> float:
    """转发壳：唯一事实源在 services.stats.metric_expected_income（Spec 47 / A03-4）。"""
    return _stats.metric_expected_income(start=start, end=end, conn=conn)


def metric_overdue_orders(conn=None) -> list:
    """转发壳：唯一事实源在 services.stats.metric_overdue_orders（Spec 47 / A03-4）。"""
    return _stats.metric_overdue_orders(conn=conn)


def metric_overdue_count(conn=None) -> int:
    """转发壳：唯一事实源在 services.stats.metric_overdue_count（Spec 47 / A03-4）。"""
    return _stats.metric_overdue_count(conn=conn)


def metric_type_distribution(conn=None, year=None, month=None) -> list:
    """转发壳：唯一事实源在 services.stats.metric_type_distribution（Spec 47 / A03-4）。"""
    return _stats.metric_type_distribution(conn=conn, year=year, month=month)


def get_dashboard_stats(start_date: str = None, end_date: str = None, preset: str = 'month') -> dict:
    """仪表盘统计（P13a 口径）。

    实现已迁 `services/stats.py`（Spec 47 卡 222 / A03-4，纯移动；口径经 CALIBER
    守卫）；db 保留同名转发壳，app.py 经 `db.` 前缀调用无需改动。
    """
    return _stats.get_dashboard_stats(start_date=start_date, end_date=end_date, preset=preset)


def get_stats_detail(metric: str, start_date: str = None, end_date: str = None, year: int = None, month: int = None) -> dict:
    """统计卡明细（小票弹窗数据源）。

    实现已迁 `services/stats.py`（Spec 47 卡 222 / A03-4，纯移动；口径经 CALIBER
    守卫）；db 保留同名转发壳，app.py 经 `db.` 前缀调用无需改动。
    """
    return _stats.get_stats_detail(metric, start_date=start_date, end_date=end_date, year=year, month=month)


def get_commission_type_distribution(year: int = None, month: int = None) -> list[dict]:
    """品类分布。

    实现已迁 `services/stats.py`（Spec 47 卡 222 / A03-4，纯移动；口径经 CALIBER
    守卫）；db 保留同名转发壳，app.py 经 `db.` 前缀调用无需改动。
    """
    return _stats.get_commission_type_distribution(year=year, month=month)


def get_top_customers(limit: int = 5) -> list[dict]:
    """消费排名"""
    conn = get_db()
    rows = conn.execute(
        "SELECT id, name, total_spent, purchase_count FROM customers ORDER BY total_spent DESC LIMIT ?",
        (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ═══════════════════════════════════════════════════════════
# 收入看板查询
# ═══════════════════════════════════════════════════════════

def get_available_years() -> list[int]:
    """年度选择器范围。

    实现已迁 `services/stats.py`（Spec 47 卡 222 / A03-4，纯移动；口径经 CALIBER
    守卫）；db 保留同名转发壳，app.py 经 `db.` 前缀调用无需改动。
    """
    return _stats.get_available_years()


def _payment_events_sql(simple_extra: str = '', installment_extra: str = '',
                        with_order_info: bool = False) -> str:
    """收款事件流子查询构建器（Spec 26 §3.1 现金口径统一数据源）。

    - simple 段：虚拟事件（ev_date=scheduled_end, ev_amount=actual_received），
      附加过滤由调用方以改造前逐字条件传入（等价性由 task-103 基线对拍证明）；
    - installment 段：真实事件（ev_date=paid_at, ev_amount=amount）到账即计，
      不含整单 payment_status 过滤。

    Spec 42 D1（退单不计入收入）：两段均内嵌 `current_stage != <refund>` 排除退单，
    供全部四个调用点共享（改一处、全出口生效）。退单 code 由 `get_refund_stage()`
    取得，为系统锁定值（STAGE_META `editable:False`，恒 `cancelled`），以字面量
    内嵌 SQL 不引入占位符参数序问题。
    ⚠️ Spec 26 §3.3 旧口径「退单分期单已到账笔计入月度图」自本处起作废。

    simple_extra / installment_extra：以 " AND ..." 形式拼接的附加 WHERE 段
    （占位符参数由调用方按 SQL 拼接顺序提供）；外层对 ev_date 统一做范围过滤。
    with_order_info：额外输出 id / project_name（小票明细用；installment 段
    同单多笔收款产出多行，每笔一行，id 重复为预期语义）。
    输出恒含 ev_mode（'simple'/'installment' 常量列；Spec 26 task-110 小票按笔
    标记分期用；聚合调用方不取该列，无影响）。
    """
    info_simple = 'id, project_name, ' if with_order_info else ''
    info_inst = 'o.id, o.project_name, ' if with_order_info else ''
    refund = get_refund_stage()   # 系统锁定 code（恒 'cancelled'），字面量安全
    return f"""SELECT {info_simple}scheduled_end AS ev_date, actual_received AS ev_amount,
               'simple' AS ev_mode
               FROM orders
               WHERE payment_mode = 'simple' AND current_stage != '{refund}'
                 AND {alive_orders_sql()}{simple_extra}
               UNION ALL
               SELECT {info_inst}p.paid_at AS ev_date, p.amount AS ev_amount,
               'installment' AS ev_mode
               FROM order_payments p JOIN orders o ON p.order_id = o.id
               WHERE o.payment_mode = 'installment'
                 AND o.current_stage != '{refund}'
                 AND {alive_orders_sql('o')}{installment_extra}"""


def _payment_events_monthly_rows(conn, year: int) -> list:
    """事件流按月求和行（月度收入/年累进两图共用）。

    simple 段过滤逐字沿用改造前 WHERE（payment_status IN PAID_STATUSES +
    scheduled_end 归月；scheduled_end IS NOT NULL 由外层范围比较自然排除
    NULL 行，语义等价）；installment 段每笔按 paid_at 归月。
    退单排除由 `_payment_events_sql` 统一实现（Spec 42 D1）——「退单 + 已结算」
    的 simple 单不再混入月度图与年累进图。
    """
    paid_sql, paid_params = _paid_status_sql()
    return conn.execute(
        f"""SELECT CAST(strftime('%m', ev_date) AS INTEGER) as m,
                   COALESCE(SUM(ev_amount), 0) as total
            FROM ({_payment_events_sql(simple_extra=f" AND {paid_sql}")})
            WHERE ev_date >= ? AND ev_date < ?
            GROUP BY m ORDER BY m""",
        (*paid_params, f"{year}-01-01", f"{year + 1}-01-01")
    ).fetchall()


def get_monthly_income_stats(year: int = None, months: int = 12) -> list[dict]:
    """月度收入统计（已到账口径）。

    实现已迁 `services/stats.py`（Spec 47 卡 222 / A03-4，纯移动；口径经 CALIBER
    守卫）；db 保留同名转发壳，app.py 经 `db.` 前缀调用无需改动。
    """
    return _stats.get_monthly_income_stats(year=year, months=months)


def get_monthly_projected_income(year: int = None, months: int = 12) -> list[dict]:
    """每月预计收入。

    实现已迁 `services/stats.py`（Spec 47 卡 222 / A03-4，纯移动；口径经 CALIBER
    守卫）；db 保留同名转发壳，app.py 经 `db.` 前缀调用无需改动。
    """
    return _stats.get_monthly_projected_income(year=year, months=months)


def get_cumulative_annual_income(year: int = None) -> list[dict]:
    """当年收入累进（已到账口径）。

    实现已迁 `services/stats.py`（Spec 47 卡 222 / A03-4，纯移动；口径经 CALIBER
    守卫）；db 保留同名转发壳，app.py 经 `db.` 前缀调用无需改动。
    """
    return _stats.get_cumulative_annual_income(year=year)


def _fill_monthly_result(rows, months, value_key):
    """将 GROUP BY 结果填充为完整月份列表"""
    row_map = {r[0]: r[1] for r in rows}
    return [{'month': f"{m}月", value_key: round(row_map.get(m, 0), 2)} for m in range(1, months + 1)]


# Spec 47（A03-4）：统计服务依赖注册 —— 必须在全部被引用的 SQL 编排 helper 之后
#（_fill_monthly_result 是本组最后定义的依赖），故置于此处而非文件前部。
# 这些 helper 仍实现于 db.py（db 的 SQL/工具层），stats 经 _DEPS 调用，不反向 import db。
# today_fn 必须是延迟求值闭包：lambda 的 __globals__ 为 db 模块字典，调用时解析到
# db.date，故测试冻结补丁 monkeypatch.setattr(db, 'date', _FrozenDate) 可自动穿透。
_stats.init(
    metric_conn=_metric_conn,
    sched_overlap_sql=_sched_overlap_sql,
    in_range_sql=_in_range_sql,
    payment_events_sql=_payment_events_sql,
    overdue_where=_overdue_where,
    apply_days_remaining=_apply_days_remaining_for_rows,
    terminal_stages=get_terminal_stages,
    done_stage=get_done_stage,
    choice_rows=get_choice_rows,
    get_db=get_db,
    safe_iso=_safe_iso,
    period_end_date=_period_end_date,
    shift_months=_shift_months,
    pct_change=_pct_change,
    preset_shift=_PRESET_SHIFT,
    preset_label=_PRESET_LABEL,
    payment_events_monthly_rows=_payment_events_monthly_rows,
    fill_monthly_result=_fill_monthly_result,
    paid_status_sql=_paid_status_sql,
    refund_stage=get_refund_stage,
    # Spec 58：统计侧的软删除过滤片段（单一真源在 db，services 不反向 import）
    alive_where=lambda: alive_orders_sql(),
    today_fn=lambda: date.today(),
    # Spec 51（卡 235）：工时统计依赖。二者定义在本调用之后，故用 lambda 延迟解析
    # （与 today_fn 同形态）；不可用直接引用，否则 import 期 NameError。
    workday_hours_fn=lambda: get_workday_hours(),
    hourly_where=lambda: _hourly_filter_sql(),
)


# ═══════════════════════════════════════════════════════════
# P20b 时薪统计（口径见 spec12 §3：已完成 且 work_hours>0 且未排除；
# 月归属 scheduled_end；汇总时薪 = SUM(actual_received)/SUM(work_hours) 加权）
# ═══════════════════════════════════════════════════════════

def _hourly_filter_sql() -> tuple[str, list]:
    """时薪统计统一过滤条件（参数化，供各统计函数拼接）"""
    return ("current_stage = ? AND work_hours > 0 AND exclude_hourly = 0", [get_done_stage()])


def _weighted_rate(amount, hours):
    """加权时薪：总实收/总工时；无工时返回 None（前端显 —）"""
    return round(amount / hours, 2) if hours else None


def get_hourly_rate_summary(year: int = None) -> dict:
    """时薪统计卡三值：本月加权时薪（自然月，跟随今天）/ 指定年加权时薪 / 平均预估偏差"""
    if year is None:
        year = date.today().year
    conn = get_db()
    cond, params = _hourly_filter_sql()
    today = date.today()
    month_row = conn.execute(
        f"""SELECT COALESCE(SUM(actual_received), 0) as amt, COALESCE(SUM(work_hours), 0) as hrs
            FROM orders
            WHERE {cond} AND {alive_orders_sql()} AND scheduled_end IS NOT NULL
              AND strftime('%Y-%m', scheduled_end) = ?""",
        tuple(params) + (f"{today.year}-{today.month:02d}",)
    ).fetchone()
    year_row = conn.execute(
        f"""SELECT COALESCE(SUM(actual_received), 0) as amt, COALESCE(SUM(work_hours), 0) as hrs
            FROM orders
            WHERE {cond} AND {alive_orders_sql()} AND scheduled_end >= ? AND scheduled_end < ?""",
        tuple(params) + (f"{year}-01-01", f"{year+1}-01-01")
    ).fetchone()
    bias_row = conn.execute(
        f"""SELECT AVG((work_hours - estimated_hours) * 1.0 / estimated_hours) as bias
            FROM orders
            WHERE {cond} AND {alive_orders_sql()} AND estimated_hours > 0
              AND scheduled_end >= ? AND scheduled_end < ?""",
        tuple(params) + (f"{year}-01-01", f"{year+1}-01-01")
    ).fetchone()
    conn.close()
    return {
        'month_rate': _weighted_rate(month_row['amt'], month_row['hrs']),
        'year_rate': _weighted_rate(year_row['amt'], year_row['hrs']),
        'avg_bias': round(bias_row['bias'], 4) if bias_row['bias'] is not None else None,
    }


def get_monthly_hourly_trend(year: int = None) -> list[dict]:
    """月度时薪趋势：12 月每月 {加权时薪, 单数, 总工时}；空月 rate=None（折线 spanGaps 断开）"""
    if year is None:
        year = date.today().year
    conn = get_db()
    cond, params = _hourly_filter_sql()
    rows = conn.execute(
        f"""SELECT CAST(strftime('%m', scheduled_end) AS INTEGER) as m,
                  COALESCE(SUM(actual_received), 0) as amt,
                  COALESCE(SUM(work_hours), 0) as hrs,
                  COUNT(*) as cnt
           FROM orders
           WHERE {cond} AND {alive_orders_sql()} AND scheduled_end >= ? AND scheduled_end < ?
           GROUP BY m ORDER BY m""",
        tuple(params) + (f"{year}-01-01", f"{year+1}-01-01")
    ).fetchall()
    conn.close()
    row_map = {r['m']: r for r in rows}
    result = []
    for m in range(1, 13):
        r = row_map.get(m)
        result.append({
            'month': f"{m}月",
            'rate': _weighted_rate(r['amt'], r['hrs']) if r else None,
            'count': r['cnt'] if r else 0,
            'hours': round(r['hrs'], 1) if r else 0,
        })
    return result


def _hourly_group_stats(group_col: str, year: int, month: int = None) -> list[dict]:
    """按维度分组的加权时薪（内部：group_col 仅取白名单列，非用户输入）"""
    conn = get_db()
    cond, params = _hourly_filter_sql()
    sql = (
        f"""SELECT COALESCE(NULLIF({group_col}, ''), '未分类') as name,
                  COALESCE(SUM(actual_received), 0) as amt,
                  COALESCE(SUM(work_hours), 0) as hrs,
                  COUNT(*) as cnt
           FROM orders
           WHERE {cond} AND {alive_orders_sql()} AND scheduled_end >= ? AND scheduled_end < ?"""
    )
    sql_params = tuple(params) + (f"{year}-01-01", f"{year+1}-01-01")
    if month:
        sql += " AND CAST(strftime('%m', scheduled_end) AS INTEGER) = ?"
        sql_params += (month,)
    sql += " GROUP BY name"
    rows = conn.execute(sql, sql_params).fetchall()
    conn.close()
    # 卡168 code 化后 group_col 存的是 code，经 choice_items 翻成中文显示名；
    # 查不到（老库未迁移中文脏值 / '未分类'）原样直通。name 供显示，code 供配色查找
    # （SOURCE_COLORS/COMMISSION_COLORS 键为 code）。
    label_map = {r['code']: r['label'] for r in get_choice_rows(group_col)}
    result = [{
        'name': label_map.get(r['name'], r['name']),
        'code': r['name'],
        'rate': _weighted_rate(r['amt'], r['hrs']),
        'count': r['cnt'],
        'hours': round(r['hrs'], 1),
    } for r in rows if r['hrs']]
    result.sort(key=lambda x: x['rate'], reverse=True)
    return result


def get_hourly_by_commission_type(year: int = None, month: int = None) -> list[dict]:
    """品类时薪对比（支持月份筛选，仿 type-distribution）"""
    if year is None:
        year = date.today().year
    return _hourly_group_stats('commission_type', year, month)


def get_hourly_by_source(year: int = None) -> list[dict]:
    """来源时薪对比（抽成后真实时薪：actual_received 已扣手续费）"""
    if year is None:
        year = date.today().year
    return _hourly_group_stats('source', year)


# ═══════════════════════════════════════════════════════════
# Spec 51（卡 235 / R05）：工时统计 + 工作日换算
# 实现在 services/stats.py（口径 CALIBER['work_hours']）；本处仅设置读取 + 转发壳。
# ═══════════════════════════════════════════════════════════

def get_workday_hours():
    """每工作日工时设置（settings.workday_hours），默认 8.0。

    非法值（缺失 / 非数字 / ≤0）返回 **None** —— 不静默降级为默认值：
    调用方据此让「工作日数」显 — 而非给出一个看似正常实则无据的数字（D13/D19 精神）。
    """
    raw = get_all_settings().get('workday_hours', '8.0')
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def get_work_hours_summary(year: int = None) -> dict:
    """年度工时总计 + 工作日换算（转发壳：实现见 services.stats.metric_work_hours）"""
    return _stats.metric_work_hours(year=year)


def get_monthly_work_hours_trend(year: int = None) -> list[dict]:
    """月度工时/工作日趋势（转发壳：实现见 services.stats.metric_monthly_work_hours）"""
    return _stats.metric_monthly_work_hours(year=year)


def get_quote_sample(commission_type: str = None) -> dict | None:
    """报价样本：严格基于相同类别(commission_type)的完成单计算。

    无类别 / 该类别无完成单 → 返回 None（不降级全局）。
    返回 {rate: 加权时薪, rates: 单笔时薪升序列表, count, scope: 'type'}。
    """
    if not commission_type:
        return None
    conn = get_db()
    cond, params = _hourly_filter_sql()
    rows = conn.execute(
        f"""SELECT actual_received, work_hours FROM orders
            WHERE {cond} AND {alive_orders_sql()}
              AND actual_received > 0 AND commission_type = ?""",
        tuple(params) + (commission_type,)
    ).fetchall()
    conn.close()
    if not rows:
        return None
    total_amt = sum(r['actual_received'] for r in rows)
    total_hrs = sum(r['work_hours'] for r in rows)
    rates = sorted(r['actual_received'] / r['work_hours'] for r in rows)
    return {
        'rate': _weighted_rate(total_amt, total_hrs),
        'rates': [round(x, 2) for x in rates],
        'count': len(rows),
        'scope': 'type',
    }


def update_order_work_hours(order_id: int, work_hours: float) -> tuple:
    """补录实际工时（补录弹窗「保存」，复用 update_order 单管线；透传 (ok, err)）"""
    return update_order(order_id, {'work_hours': work_hours})


def set_order_exclude_hourly(order_id: int) -> tuple:
    """单订单排除时薪统计（补录弹窗「此单不统计」，永不再弹；透传 (ok, err)）"""
    return update_order(order_id, {'exclude_hourly': 1})


# ═══════════════════════════════════════════════════════════
# 客户 CRUD
# ═══════════════════════════════════════════════════════════

def create_customer(data: dict) -> int:
    """创建客户

    #40 P3：UNIQUE 冲突转应用层 ValueError（路由返 400），
    try/finally 保证异常路径连接也关闭。
    """
    conn = get_db()
    try:
        cur = conn.execute(
            """INSERT INTO customers (name, platform_url, preferences, notes, tags, is_vip, discount_pct)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (data['name'], data.get('platform_url', ''),
             data.get('preferences', ''), data.get('notes', ''),
             data.get('tags', ''),
             int(data.get('is_vip') or 0),  # Spec19：is_vip 仅徽标语义（D6）
             data.get('discount_pct'))  # Spec19：None = 不打折（D2）
        )
        cid = cur.lastrowid
        conn.commit()
        return cid
    except sqlite3.IntegrityError:
        logging.error("create_customer: 客户名已存在 name=%r", data.get('name'))
        raise ValueError('客户名已存在')
    finally:
        conn.close()


def get_or_create_customer_by_name(name: str, conn=None) -> int:
    """按名精确匹配客户，不存在则新建（Spec 53 卡 241：CSV 导入客户解析）。

    `conn` 提供时在调用方事务内执行（导入批处理单事务）；否则自开事务。
    名称 trim 后空串 → ValueError。UNIQUE 冲突（并发/脏数据）→ ValueError。
    返回客户 id。
    """
    name = (name or '').strip()
    if not name:
        raise ValueError('客户名称为空')
    if conn is not None:
        return _get_or_create_customer_by_name_conn(name, conn)
    with transaction() as c:
        return _get_or_create_customer_by_name_conn(name, c)


def _get_or_create_customer_by_name_conn(name: str, conn) -> int:
    row = conn.execute('SELECT id FROM customers WHERE name = ?', (name,)).fetchone()
    if row is not None:
        return row[0]
    try:
        cur = conn.execute('INSERT INTO customers (name) VALUES (?)', (name,))
    except sqlite3.IntegrityError:
        raise ValueError(f'客户名已存在：{name}')
    return cur.lastrowid


def get_customer(customer_id: int) -> dict | None:
    """获取单个客户"""
    conn = get_db()
    row = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_customer_by_platform_url(platform_url: str) -> dict | None:
    """按平台链接精确匹配客户（稳定标识：客户改名不影响匹配，避免重复建客户）"""
    if not platform_url:
        return None
    conn = get_db()
    row = conn.execute("SELECT * FROM customers WHERE platform_url = ?", (platform_url,)).fetchone()
    conn.close()
    return dict(row) if row else None


# P13b I2 客户排序列白名单
_CUSTOMER_SORT_COLUMNS = {'id', 'name', 'total_spent', 'purchase_count'}


def list_customers(search: str = None, sort: str = None, direction: str = None) -> list[dict]:
    """客户列表（P13b I1：搜索含 notes；I2：四列排序，默认 total_spent DESC）"""
    conn = get_db()
    where, params = '', []
    if search:
        where = "WHERE name LIKE ? OR notes LIKE ?"
        params = [f"%{search}%", f"%{search}%"]

    if sort in _CUSTOMER_SORT_COLUMNS and direction in ('asc', 'desc'):
        dir_sql = 'DESC' if direction == 'desc' else 'ASC'
        if sort == 'name':
            order_by = f"name IS NULL ASC, name {dir_sql}"
        else:
            order_by = f"{sort} {dir_sql}"
    else:
        order_by = "total_spent DESC"

    rows = conn.execute(f"SELECT * FROM customers {where} ORDER BY {order_by}", params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def update_customer(customer_id: int, data: dict) -> bool:
    """更新客户"""
    if not data:
        return False
    # 列名白名单，防止注入
    valid_cols = {'name', 'platform_url', 'former_names', 'preferences', 'notes', 'total_spent', 'purchase_count', 'tags',
                  'is_vip', 'discount_pct'}  # Spec19 VIP 折扣（D6：is_vip 仅徽标语义）
    data = {k: v for k, v in data.items() if k in valid_cols}
    if not data:
        return False
    data['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    set_clause = ', '.join([f"{k} = ?" for k in data.keys()])
    conn = get_db()
    try:
        conn.execute(f"UPDATE customers SET {set_clause} WHERE id = ?", list(data.values()) + [customer_id])
        conn.commit()
    finally:
        # UNIQUE 冲突等异常也必须关闭连接，否则泄漏连接持有写锁，阻塞后续写入
        conn.close()
    return True


def delete_customer(customer_id: int) -> bool:
    """删除客户"""
    conn = get_db()
    conn.execute("DELETE FROM customers WHERE id = ?", (customer_id,))
    conn.commit()
    conn.close()
    return True


def get_customer_orders(customer_id: int) -> list[dict]:
    """客户的所有订单"""
    conn = get_db()
    rows = conn.execute(
        f"SELECT * FROM orders WHERE customer_id = ? AND {alive_orders_sql()} "
        f"ORDER BY created_at DESC",
        (customer_id,)
    ).fetchall()
    conn.close()
    return _apply_days_remaining_for_rows([dict(r) for r in rows])


def get_customer_images(customer_id: int) -> list[dict]:
    """客户名下所有订单的作品图片（用于客户详情作品画廊，P15f）。

    返回每条 order_images 记录并附带所属订单的 project_name，
    按订单创建时间倒序、组内 sort_order/id 升序排列。"""
    conn = get_db()
    rows = conn.execute(
        f"""SELECT oi.*, o.project_name AS project_name, o.id AS order_id
           FROM order_images oi
           JOIN orders o ON oi.order_id = o.id
           WHERE o.customer_id = ? AND {alive_orders_sql('o')}
           ORDER BY o.created_at DESC, oi.sort_order, oi.id""",
        (customer_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def recalc_customer_stats(customer_id: int, conn=None) -> None:
    """重新计算客户的 total_spent 和 purchase_count。

    口径：仅统计已归档且已完成且已结算的订单 SUM(actual_received) / COUNT——
    排除进行中、未收款、退单，仅计入已实收金额。
    conn：事务连接复用，传入则不 commit/close。
    """
    if not customer_id:
        return
    own = conn is None
    if own:
        conn = get_db()
    done_vals = _enum_sql_values('stage', {get_done_stage()})
    paid_vals = _enum_sql_values('payment', get_paid_statuses())
    row = conn.execute(
        f"""SELECT COUNT(*) as cnt, COALESCE(SUM(actual_received), 0) as total
           FROM orders
           WHERE customer_id = ?
             AND {alive_orders_sql()}
             AND is_archived = 1
             AND current_stage IN ({','.join('?' * len(done_vals))})
             AND payment_status IN ({','.join('?' * len(paid_vals))})""",
        [customer_id] + done_vals + paid_vals
    ).fetchone()
    conn.execute(
        "UPDATE customers SET total_spent = ?, purchase_count = ?, updated_at = datetime('now','localtime') WHERE id = ?",
        (row['total'], row['cnt'], customer_id)
    )
    if own:
        conn.commit()
        conn.close()


# ═══════════════════════════════════════════════════════════
# 小工具数据层（Spec 22：002 回复模板 / 003 价目表）
# ═══════════════════════════════════════════════════════════

# ── 002 回复模板（reply_templates）──

def create_reply_template(group_name: str, title: str, content: str) -> int:
    """新建回复模板，返回新记录 ID。"""
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO reply_templates (group_name, title, content) VALUES (?, ?, ?)",
        ((group_name or '').strip() or '未分组', title, content)
    )
    tid = cur.lastrowid
    conn.commit()
    conn.close()
    return tid


def update_reply_template(tid: int, group_name: str, title: str, content: str) -> bool:
    """全量更新回复模板（分组/标题/内容）。"""
    conn = get_db()
    cur = conn.execute(
        "UPDATE reply_templates SET group_name = ?, title = ?, content = ?, "
        "updated_at = datetime('now','localtime') WHERE id = ?",
        ((group_name or '').strip() or '未分组', title, content, tid)
    )
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def delete_reply_template(tid: int) -> bool:
    conn = get_db()
    cur = conn.execute("DELETE FROM reply_templates WHERE id = ?", (tid,))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def get_reply_template(tid: int) -> dict | None:
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM reply_templates WHERE id = ?", (tid,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def list_reply_templates(group: str | None = None) -> list[dict]:
    """回复模板列表；group 传入则按分组过滤（「全部」由路由层不传实现）。"""
    conn = get_db()
    if group:
        rows = conn.execute(
            "SELECT * FROM reply_templates WHERE group_name = ? "
            "ORDER BY group_name, sort_order, id",
            (group,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM reply_templates ORDER BY group_name, sort_order, id"
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def list_reply_groups() -> list[dict]:
    """分组统计 [{name, count}]（「全部」/「未分组」由路由层合成）。"""
    conn = get_db()
    rows = conn.execute(
        "SELECT group_name AS name, COUNT(*) AS count FROM reply_templates "
        "GROUP BY group_name ORDER BY group_name"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def rename_reply_group(old_name: str, new_name: str) -> int:
    """重命名分组（事务批量更新组内全部模板）。返回受影响条数。"""
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE reply_templates SET group_name = ?, updated_at = datetime('now','localtime') "
            "WHERE group_name = ?",
            (new_name, old_name)
        )
        return cur.rowcount


def delete_reply_group(group_name: str) -> int:
    """删除分组：组内模板归「未分组」（事务）。返回受影响条数。"""
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE reply_templates SET group_name = '未分组', updated_at = datetime('now','localtime') "
            "WHERE group_name = ? AND group_name != '未分组'",
            (group_name,)
        )
        return cur.rowcount


# ── 003 价目表（pricelist_items + pricelist_images）──

# 更新列白名单（T22.14：update_pricelist_item 只允许这些列）
PRICELIST_UPDATABLE_COLUMNS = {
    'category', 'name', 'price', 'price_max', 'unit', 'description',
    'example_image_path', 'sort_order',
}

# 每项目例图上限（2026-08-12 UX 改造：多例图横排；2026-08-16 Spec 30 扩容 3→10）
PRICELIST_IMAGE_LIMIT = 10


def _pricelist_image_to_dict(row) -> dict:
    """例图行转 dict 并派生 thumb_url/preview_url（image_path 存 preview 相对路径）。

    历史数据（08-12 前上传）可能只有 preview_ 没有 thumb_ 文件 → thumb_url 回退到
    preview_url，避免编辑页缩略图 404（2026-12-23 实测 8 张历史例图全 404）。
    """
    d = dict(row)
    path = d.get('image_path') or ''
    if path:
        d['preview_url'] = '/uploads/' + path
        thumb = path.replace('/preview_', '/thumb_')
        d['thumb_url'] = '/uploads/' + thumb if _upload_rel_exists(thumb) else d['preview_url']
    else:
        d['preview_url'] = ''
        d['thumb_url'] = ''
    return d


def _upload_rel_exists(rel_path: str) -> bool:
    """uploads 下相对路径是否存在（仅文件检查，不读内容；失败返回 False 走回退）。"""
    try:
        base = os.path.join((_db_dir and _db_dir()) or data_dir(), 'uploads')
        return os.path.isfile(os.path.join(base, rel_path))
    except Exception:
        return False


def _pricelist_row_to_dict(row, images: list | None = None) -> dict:
    """项目行转 dict；images 由调用方装配，thumb/preview 取首图（列表卡兼容）。"""
    d = dict(row)
    imgs = images if images is not None else []
    d['images'] = imgs
    if imgs:
        d['thumb_url'] = imgs[0]['thumb_url']
        d['preview_url'] = imgs[0]['preview_url']
    else:
        d['thumb_url'] = ''
        d['preview_url'] = ''
    return d


def create_pricelist_item(data: dict, preset_id: int | None = None) -> int:
    """新建价目表项目，返回新记录 ID。preset_id=None → 默认预设。

    category 传展示名；若该预设已有同名分类（库内键带 \\x1f 后缀）则解析成库内键存储。
    """
    if preset_id is None:
        preset_id = get_default_pricelist_preset_id()
    conn = get_db()
    cat = data.get('category', '默认')
    try:
        key = _resolve_cat_key(conn, preset_id, cat) or cat
    finally:
        pass
    cur = conn.execute(
        "INSERT INTO pricelist_items (category, name, price, price_max, unit, description, preset_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (key, data['name'], data.get('price', 0),
         data.get('price_max'), data.get('unit', ''), data.get('description', ''), preset_id)
    )
    iid = cur.lastrowid
    conn.commit()
    conn.close()
    return iid


def update_pricelist_item(iid: int, data: dict) -> bool:
    """按列白名单更新价目表项目。

    category 传展示名；若该预设内已有同名分类（库内键带 \\x1f 后缀）则解析为库内键。
    """
    conn = get_db()
    row = conn.execute("SELECT preset_id FROM pricelist_items WHERE id = ?", (iid,)).fetchone()
    preset_id = int(row['preset_id']) if (row and row['preset_id']) else get_default_pricelist_preset_id()
    data = dict(data)
    if 'category' in data:
        data['category'] = _resolve_cat_key(conn, preset_id, str(data['category']).strip()) or data['category']
    sets = []
    params = []
    for k, v in data.items():
        if k in PRICELIST_UPDATABLE_COLUMNS:
            sets.append(f"{k} = ?")
            params.append(v)
    if not sets:
        conn.close()
        return False
    cur = conn.execute(
        f"UPDATE pricelist_items SET {', '.join(sets)}, "
        "updated_at = datetime('now','localtime') WHERE id = ?",
        (*params, iid)
    )
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def get_pricelist_item(iid: int) -> dict | None:
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM pricelist_items WHERE id = ?", (iid,)
    ).fetchone()
    if not row:
        conn.close()
        return None
    img_rows = conn.execute(
        "SELECT * FROM pricelist_images WHERE item_id = ? ORDER BY sort_order, id", (iid,)
    ).fetchall()
    conn.close()
    d = _pricelist_row_to_dict(row, [_pricelist_image_to_dict(r) for r in img_rows])
    d['category'] = _cat_label(d.get('category'))
    return d


def list_pricelist_items(*, include_hidden: bool = False,
                         preset_id: int | None = None) -> list[dict]:
    """项目列表（按分类 → 排序 → id）；例图单次查询按 item_id 分组装配（防 N+1）。

    preset_id=None → 默认预设（第一份预设）；显式传 id → 该预设。
    include_hidden=False（默认，预览/成品）会剔除「隐藏分类」下的项目；
    编辑看板传 include_hidden=True 以展示全部。未知分类（不在表内）视为可见。
    """
    if preset_id is None:
        preset_id = get_default_pricelist_preset_id()
    conn = get_db()
    try:
        hidden = {r['name'] for r in conn.execute(
            "SELECT name FROM pricelist_categories WHERE visible = 0 AND COALESCE(preset_id, 0) = ?",
            (preset_id,))}
        rows = conn.execute(
            "SELECT * FROM pricelist_items WHERE COALESCE(preset_id, 0) = ? "
            "ORDER BY category, sort_order, id", (preset_id,)
        ).fetchall()
        img_rows = conn.execute(
            "SELECT * FROM pricelist_images ORDER BY item_id, sort_order, id"
        ).fetchall()
    finally:
        conn.close()
    by_item: dict[int, list] = {}
    for r in img_rows:
        by_item.setdefault(r['item_id'], []).append(_pricelist_image_to_dict(r))
    out = [_pricelist_row_to_dict(r, by_item.get(r['id'], [])) for r in rows]
    if not include_hidden and hidden:
        out = [it for it in out if it.get('category') not in hidden]
    # 展示名：库内键（可能带 \x1f 后缀）→ 原名（调用方/模板/导出都只见原名）
    for it in out:
        it['category'] = _cat_label(it.get('category'))
    return out


_PRICELIST_CATEGORY_ORDER_KEY = 'pricelist_category_order'


def _seed_pricelist_categories(conn) -> None:
    """幂等播种：项目里出现过的分类 → pricelist_categories 行（不改已有行）。

    历史顺序 migration：settings.pricelist_category_order（逗号串）仅用于首次播种时
    的 sort_order；播种后以表内 sort_order 为准（旧键保留不删，供回滚读取）。
    """
    existing = {r['name'] for r in conn.execute("SELECT name FROM pricelist_categories")}
    order_raw = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (_PRICELIST_CATEGORY_ORDER_KEY,)).fetchone()
    order = [c for c in (order_raw['value'] if order_raw else '').split(',') if c]
    cats = [r['category'] for r in conn.execute(
        "SELECT DISTINCT category FROM pricelist_items WHERE category IS NOT NULL AND category != ''")]
    # 按用户自定义顺序在前、其余按项目内出现顺序补后
    ordered = [c for c in order if c in cats] + [c for c in cats if c not in order]
    next_sort = (conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM pricelist_categories").fetchone()[0] or 0)
    for i, name in enumerate(ordered):
        if name in existing:
            continue
        conn.execute(
            "INSERT INTO pricelist_categories (name, sort_order, visible) VALUES (?, ?, 1)",
            (name, next_sort + i))
        existing.add(name)


_PRICELIST_DEFAULT_PRESET_NAME = '价目表'


def list_pricelist_presets() -> list[dict]:
    """价目表预设列表（按 sort_order, id 升序）。每份预设 = 一张独立价目表。"""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM pricelist_items i WHERE COALESCE(i.preset_id, 0) = p.id) AS item_count, "
            "(SELECT COUNT(*) FROM pricelist_categories c WHERE COALESCE(c.preset_id, 0) = p.id) AS category_count "
            "FROM pricelist_presets p ORDER BY p.sort_order, p.id").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_pricelist_preset(pid: int) -> dict | None:
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM pricelist_presets WHERE id = ?", (pid,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_default_pricelist_preset_id() -> int:
    """第一个预设 id（默认预设）。无预设时先播种一个。"""
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id FROM pricelist_presets ORDER BY sort_order, id LIMIT 1").fetchone()
        if row:
            return int(row['id'])
    finally:
        conn.close()
    pid = create_pricelist_preset(_PRICELIST_DEFAULT_PRESET_NAME, title='价目表')
    return pid if isinstance(pid, int) else _PRICELIST_DEFAULT_PRESET_NAME


def create_pricelist_preset(name: str, title: str = '') -> int | None:
    """新建预设（可空）。name 必须非空；返回新 id 或 None（校验失败）。"""
    name = str(name or '').strip()
    if not name or len(name) > 100:
        return None
    conn = get_db()
    try:
        next_sort = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM pricelist_presets").fetchone()[0] or 0
        cur = conn.execute(
            "INSERT INTO pricelist_presets (name, title, sort_order) VALUES (?, ?, ?)",
            (name, str(title or '').strip(), next_sort))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def update_pricelist_preset(pid: int, *, name: str | None = None,
                            title: str | None = None, note: str | None = None) -> bool:
    """更新预设字段（只改传入的列）；返回是否命中。"""
    sets, params = [], []
    for k, v in (('name', name), ('title', title), ('note', note)):
        if v is not None:
            sets.append(f"{k} = ?")
            params.append(str(v).strip())
    if not sets:
        return False
    conn = get_db()
    try:
        cur = conn.execute(
            f"UPDATE pricelist_presets SET {', '.join(sets)}, "
            "updated_at = datetime('now','localtime') WHERE id = ?", (*params, pid))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_pricelist_preset(pid: int, *, repoint_default_to: int | None = None) -> tuple:
    """删除预设及其分类/项目（事务内）。至少保留一个预设。

    repoint_default_to：删除的是「默认预设（第一份）」时，需把 NULL preset_id 的历史
    孤儿数据（老数据未归属）重指到该 id，避免删除后变孤儿。管理入口按顺序自动传下一预设。
    返回 (ok, 错误)。
    """
    conn = get_db()
    try:
        rows = conn.execute("SELECT id FROM pricelist_presets ORDER BY sort_order, id").fetchall()
        ids = [r['id'] for r in rows]
        if len(ids) <= 1:
            return (False, '至少保留一个预设')
        if pid not in ids:
            return (False, '预设不存在')
        conn.execute("DELETE FROM pricelist_items WHERE COALESCE(preset_id, 0) = ?", (pid,))
        conn.execute("DELETE FROM pricelist_categories WHERE COALESCE(preset_id, 0) = ?", (pid,))
        conn.execute("DELETE FROM pricelist_presets WHERE id = ?", (pid,))
        # 若删的是默认预设：把旧孤儿（NULL preset_id）重指到下一预设，避免历史数据变无主
        if ids[0] == pid and repoint_default_to is not None:
            nxt = ids[ids.index(pid) + 1] if len(ids) > 1 else None
            if nxt:
                conn.execute("UPDATE pricelist_items SET preset_id = ? WHERE preset_id IS NULL", (nxt,))
                conn.execute("UPDATE pricelist_categories SET preset_id = ? WHERE preset_id IS NULL", (nxt,))
        conn.commit()
        return (True, '')
    finally:
        conn.close()


def duplicate_pricelist_preset(pid: int) -> int | None:
    """复制预设（深拷贝：名称/标题/附注 + 分类 + 项目；例图只拷路径记录，物理文件共享）。

    分类名经 `_unique_cat_label` 取库内唯一键：旧库 pricelist_categories.name 仍带全局
    UNIQUE 约束（只加不改，不能重建表），直接拷原名会 IntegrityError（复制预设 500）。
    项目表的 category 用「分类旧键→新键」映射改写，保证新预设内分类与项目一一对应。
    """
    conn = get_db()
    try:
        src = conn.execute("SELECT * FROM pricelist_presets WHERE id = ?", (pid,)).fetchone()
        if not src:
            return None
        next_sort = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM pricelist_presets").fetchone()[0] or 0
        cur = conn.execute(
            "INSERT INTO pricelist_presets (name, title, note, sort_order) VALUES (?, ?, ?, ?)",
            (src['name'] + ' 副本', src['title'], src['note'], next_sort))
        npid = cur.lastrowid
        cat_map: dict[str, str] = {}
        for c in conn.execute(
                "SELECT * FROM pricelist_categories WHERE COALESCE(preset_id, 0) = ? ORDER BY sort_order, id",
                (pid,)).fetchall():
            new_key = _unique_cat_label(conn, npid, _cat_label(c['name']))
            cat_map[c['name']] = new_key
            conn.execute(
                "INSERT INTO pricelist_categories (name, sort_order, visible, preset_id) VALUES (?, ?, ?, ?)",
                (new_key, c['sort_order'], c['visible'], npid))
        for it in conn.execute(
                "SELECT * FROM pricelist_items WHERE COALESCE(preset_id, 0) = ? ORDER BY category, sort_order, id",
                (pid,)).fetchall():
            new_cat = cat_map.get(it['category'], it['category'])
            cur2 = conn.execute(
                "INSERT INTO pricelist_items (category, name, price, price_max, unit, description, sort_order, preset_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (new_cat, it['name'], it['price'], it['price_max'], it['unit'],
                 it['description'], it['sort_order'], npid))
            nit = cur2.lastrowid
            for img in conn.execute(
                    "SELECT * FROM pricelist_images WHERE item_id = ? ORDER BY sort_order, id",
                    (it['id'],)).fetchall():
                conn.execute(
                    "INSERT INTO pricelist_images (item_id, image_path, sort_order) VALUES (?, ?, ?)",
                    (nit, img['image_path'], img['sort_order']))
        conn.commit()
        return npid
    finally:
        conn.close()


def _seed_pricelist_presets(conn) -> None:
    """幂等播种：无预设时建「默认价目表」预设；把所有 preset_id 为 NULL 的分类/项目归入它；
    并把旧的 settings.pricelist_meta（title/note）迁入该预设（迁移后旧键保留，兼容回滚）。"""
    row = conn.execute("SELECT id FROM pricelist_presets ORDER BY sort_order, id LIMIT 1").fetchone()
    if not row:
        meta_raw = conn.execute(
            "SELECT value FROM settings WHERE key = 'pricelist_meta'").fetchone()
        title, note = '', ''
        if meta_raw and meta_raw['value']:
            try:
                meta = json.loads(meta_raw['value'])
                title = str(meta.get('title') or '')
                note = str(meta.get('note') or '')
            except Exception:
                pass
        cur = conn.execute(
            "INSERT INTO pricelist_presets (name, title, note, sort_order) VALUES (?, ?, ?, 0)",
            (_PRICELIST_DEFAULT_PRESET_NAME, title or '价目表', note))
        pid = cur.lastrowid
    else:
        pid = row['id']
    conn.execute("UPDATE pricelist_categories SET preset_id = ? WHERE preset_id IS NULL", (pid,))
    conn.execute("UPDATE pricelist_items SET preset_id = ? WHERE preset_id IS NULL", (pid,))
    conn.commit()


def _cat_scope_names(conn, preset_id: int) -> list[str]:
    """某预设内已存在的分类名（含历史脏分类：项目表里出现但未登记进分类表的）。"""
    names = {r['name'] for r in conn.execute(
        "SELECT name FROM pricelist_categories WHERE COALESCE(preset_id, 0) = ?", (preset_id,))}
    for r in conn.execute(
            "SELECT DISTINCT category FROM pricelist_items "
            "WHERE COALESCE(preset_id, 0) = ? AND category IS NOT NULL AND category != ''",
            (preset_id,)):
        names.add(r['category'])
    return sorted(names)


def _unique_cat_label(conn, preset_id: int, wanted: str) -> str:
    """求一个库内全局唯一、但界面上显示无痕的分类名（用于两个预设出现同名分类）。

    旧库 pricelist_categories.name 仍带全局 UNIQUE（只加不改铁律，不能重建表）。
    解法：同预设内复用原名；跨预设撞名时，库内名为「原name\x1f<pid>」，展示层
    统一经 `_cat_label()` 去掉 \x1f 后缀（不可见分隔符，GUI/导出都显示原名）。
    幂等：同名同预设再次调用返回同一个库内键。
    """
    wanted = str(wanted or '').strip()
    if not wanted:
        return wanted
    # 同预设已有 → 直接用（含带后缀键的情况）
    for n in _cat_scope_names(conn, preset_id):
        if _cat_label(n) == wanted:
            return n
    # 检查全局是否被别处占用
    taken = {r['name'] for r in conn.execute("SELECT name FROM pricelist_categories")}
    if wanted not in taken:
        return wanted
    scoped = f"{wanted}\x1f{preset_id}"
    if scoped not in taken:
        return scoped
    i = 2
    while f"{scoped}\x1f{i}" in taken:
        i += 1
    return f"{scoped}\x1f{i}"


def _cat_label(storage_name: str) -> str:
    """分类的展示名（去掉跨预设同名时附加的 \\x1f 后缀）。无后缀原样返回。"""
    if not isinstance(storage_name, str):
        return storage_name
    return storage_name.split('\x1f', 1)[0]


def list_pricelist_categories(preset_id: int | None = None) -> list[dict]:
    """价目表分类列表（按 sort_order, id 升序）。含空分类。

    preset_id=None → 默认预设（第一份预设）；显式传 id → 该预设。
    item_count 为即时统计（含 hidden 状态），供编辑器/表单展示。
    返回的 name 为展示名（跨预设同名时库内带 \\x1f 后缀，此处去掉）。
    """
    if preset_id is None:
        preset_id = get_default_pricelist_preset_id()
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM pricelist_items i "
            " WHERE i.category = c.name AND COALESCE(i.preset_id, 0) = COALESCE(c.preset_id, 0)) AS item_count "
            "FROM pricelist_categories c WHERE COALESCE(c.preset_id, 0) = ? ORDER BY c.sort_order, c.id",
            (preset_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['name'] = _cat_label(d.get('name'))
            out.append(d)
        return out
    finally:
        conn.close()


def _resolve_cat_key(conn, preset_id: int, name: str) -> str | None:
    """把展示名解析成该预设内的库内键（可能带 \\x1f 后缀）；找不到返回 None。"""
    row = conn.execute(
        "SELECT name FROM pricelist_categories WHERE COALESCE(preset_id, 0) = ?", (preset_id,)).fetchall()
    for r in row:
        if _cat_label(r['name']) == name:
            return r['name']
    # 项目表里的脏分类（未登记进分类表）兜底
    for r in conn.execute(
            "SELECT DISTINCT category FROM pricelist_items "
            "WHERE COALESCE(preset_id, 0) = ? AND category = ?", (preset_id, name)).fetchall():
        return r['category']
    return None


def create_pricelist_category(name: str, preset_id: int | None = None) -> tuple:
    """新建分类（可空，无项目也行）。返回 (ok, 结果或错误文案)。

    重名判定作用域为预设内（同预设同名才拒绝）。preset_id=None → 默认预设。
    跨预设同名时库内名用带 \\x1f 后缀的键，展示名保持原名（见 _unique_cat_label）。
    """
    name = str(name or '').strip()
    if not name:
        return (False, '分类名不能为空')
    if ',' in name:
        return (False, '分类名不能包含英文逗号')
    if len(name) > 50:
        return (False, '分类名最长 50 字')
    if preset_id is None:
        preset_id = get_default_pricelist_preset_id()
    conn = get_db()
    try:
        if name in {_cat_label(n) for n in _cat_scope_names(conn, preset_id)}:
            existing = next((n for n in
                             (r['name'] for r in conn.execute(
                                 "SELECT name FROM pricelist_categories "
                                 "WHERE COALESCE(preset_id, 0) = ?", (preset_id,)))
                             if _cat_label(n) == name), None)
            if existing:
                return (False, f'分类「{name}」已存在')
        key = _unique_cat_label(conn, preset_id, name)
        next_sort = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM pricelist_categories "
            "WHERE COALESCE(preset_id, 0) = ?", (preset_id,)).fetchone()[0] or 0
        conn.execute(
            "INSERT INTO pricelist_categories (name, sort_order, visible, preset_id) VALUES (?, ?, 1, ?)",
            (key, next_sort, preset_id))
        conn.commit()
        return (True, name)
    finally:
        conn.close()


def rename_pricelist_category(old_name: str, new_name: str,
                              preset_id: int | None = None) -> tuple:
    """重命名分类：同步改该预设内 pricelist_items.category（同事务，保持数据一致）。

    返回 (ok, 错误文案)。new_name 与同预设内现有分类重名 → 拒绝（防分类合并歧义）。
    """
    old_name = str(old_name or '').strip()
    new_name = str(new_name or '').strip()
    if not old_name or not new_name:
        return (False, '分类名不能为空')
    if ',' in new_name:
        return (False, '分类名不能包含英文逗号')
    if len(new_name) > 50:
        return (False, '分类名最长 50 字')
    if old_name == new_name:
        return (True, '')
    if preset_id is None:
        preset_id = get_default_pricelist_preset_id()
    conn = get_db()
    try:
        old_key = _resolve_cat_key(conn, preset_id, old_name)
        if not old_key:
            return (False, f'分类「{old_name}」不存在')
        if _resolve_cat_key(conn, preset_id, new_name):
            return (False, f'分类「{new_name}」已存在')
        new_key = _unique_cat_label(conn, preset_id, new_name)
        conn.execute(
            "UPDATE pricelist_categories SET name = ? WHERE name = ? AND COALESCE(preset_id, 0) = ?",
            (new_key, old_key, preset_id))
        conn.execute(
            "UPDATE pricelist_items SET category = ? WHERE category = ? AND COALESCE(preset_id, 0) = ?",
            (new_key, old_key, preset_id))
        conn.commit()
        return (True, '')
    finally:
        conn.close()


def set_pricelist_category_visible(name: str, visible: bool,
                                   preset_id: int | None = None) -> tuple:
    """切换分类显隐（visible=0 仅编辑看板可见，预览成品不出现）。返回 (ok, 错误)。"""
    name = str(name or '').strip()
    if preset_id is None:
        preset_id = get_default_pricelist_preset_id()
    conn = get_db()
    try:
        key = _resolve_cat_key(conn, preset_id, name) or name
        cur = conn.execute(
            "UPDATE pricelist_categories SET visible = ? WHERE name = ? AND COALESCE(preset_id, 0) = ?",
            (1 if visible else 0, key, preset_id))
        conn.commit()
        if cur.rowcount == 0:
            return (False, f'分类「{name}」不存在')
        return (True, '')
    finally:
        conn.close()


def delete_pricelist_category(name: str, preset_id: int | None = None) -> tuple:
    """删除分类。返回 (ok, 结果或错误文案)。

    边界（D3）：分类下还有项目 → 拒绝（先清空或迁移项目）；仅空分类可删。
    作用域为预设内。
    """
    name = str(name or '').strip()
    if preset_id is None:
        preset_id = get_default_pricelist_preset_id()
    conn = get_db()
    try:
        key = _resolve_cat_key(conn, preset_id, name) or name
        cnt = conn.execute(
            "SELECT COUNT(*) FROM pricelist_items WHERE category = ? AND COALESCE(preset_id, 0) = ?",
            (key, preset_id)).fetchone()[0]
        if cnt:
            return (False, f'分类「{name}」下还有 {cnt} 个项目，先把项目移走或删除')
        cur = conn.execute(
            "DELETE FROM pricelist_categories WHERE name = ? AND COALESCE(preset_id, 0) = ?",
            (key, preset_id))
        conn.commit()
        if cur.rowcount == 0:
            return (False, f'分类「{name}」不存在')
        return (True, '')
    finally:
        conn.close()


def reorder_pricelist_categories(categories: list, preset_id: int | None = None) -> None:
    """按传入顺序写分类 sort_order（作用域为预设；settings 旧键仅默认预设同步保留兼容）。"""
    names = [str(c).strip() for c in categories if str(c).strip()]
    if preset_id is None:
        preset_id = get_default_pricelist_preset_id()
    conn = get_db()
    try:
        for i, name in enumerate(names):
            key = _resolve_cat_key(conn, preset_id, name) or name
            conn.execute(
                "UPDATE pricelist_categories SET sort_order = ? WHERE name = ? AND COALESCE(preset_id, 0) = ?",
                (i, key, preset_id))
        conn.commit()
    finally:
        conn.close()
    if preset_id == get_default_pricelist_preset_id():
        set_pricelist_category_order(names)


def get_pricelist_category_order() -> list:
    """价目表分类显示顺序（settings 表逗号分隔序列）。
    空库 / 缺失 / 空串 → 返回 []；未列入的新分类由调用方追加末尾。
    """
    raw = get_all_settings().get(_PRICELIST_CATEGORY_ORDER_KEY, '')
    if not raw:
        return []
    return [c for c in raw.split(',') if c]


def set_pricelist_category_order(categories: list) -> None:
    """写入价目表分类显示顺序（逗号分隔序列到 settings 表）。"""
    val = ','.join(str(c) for c in categories)
    update_settings({_PRICELIST_CATEGORY_ORDER_KEY: val})


def delete_pricelist_item(iid: int) -> dict | None:
    """删除价目表项目，返回被删行（含 example_image_path，供调用方清理 uploads）。"""
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM pricelist_items WHERE id = ?", (iid,)
    ).fetchone()
    if not row:
        conn.close()
        return None
    conn.execute("DELETE FROM pricelist_items WHERE id = ?", (iid,))
    conn.commit()
    conn.close()
    return dict(row)


def reorder_pricelist(ids: list[int]) -> None:
    """拖拽排序：事务内按数组顺序写 sort_order（同分类内排序）。"""
    if not ids:
        return
    with transaction() as conn:
        for idx, iid in enumerate(ids):
            conn.execute(
                "UPDATE pricelist_items SET sort_order = ? WHERE id = ?",
                (idx, iid)
            )


# ── 价目表例图（pricelist_images：每项目最多 PRICELIST_IMAGE_LIMIT 张）──

def get_pricelist_images(item_id: int) -> list[dict]:
    """项目全部例图，按 sort_order/id 升序。"""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM pricelist_images WHERE item_id = ? ORDER BY sort_order, id",
        (item_id,)).fetchall()
    conn.close()
    return [_pricelist_image_to_dict(r) for r in rows]


def count_pricelist_images(item_id: int) -> int:
    conn = get_db()
    n = conn.execute(
        "SELECT COUNT(*) FROM pricelist_images WHERE item_id = ?", (item_id,)
    ).fetchone()[0]
    conn.close()
    return n


def add_pricelist_image(item_id: int, image_path: str) -> int:
    """追加例图记录，sort_order 取当前最大值+1，返回新记录 id。"""
    conn = get_db()
    row = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 AS next FROM pricelist_images WHERE item_id = ?",
        (item_id,)).fetchone()
    next_sort = row['next'] if row else 0
    cur = conn.execute(
        "INSERT INTO pricelist_images (item_id, image_path, sort_order) VALUES (?, ?, ?)",
        (item_id, image_path, next_sort))
    conn.commit()
    image_id = cur.lastrowid
    conn.close()
    return image_id


def get_pricelist_image(image_id: int) -> dict | None:
    """按 id 取单条例图记录（含派生 URL）。"""
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM pricelist_images WHERE id = ?", (image_id,)
    ).fetchone()
    conn.close()
    return _pricelist_image_to_dict(row) if row else None


def delete_pricelist_image(image_id: int) -> dict | None:
    """删除例图记录，返回被删行（含 item_id/image_path，供调用方清理文件）。"""
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM pricelist_images WHERE id = ?", (image_id,)
    ).fetchone()
    if not row:
        conn.close()
        return None
    conn.execute("DELETE FROM pricelist_images WHERE id = ?", (image_id,))
    conn.commit()
    conn.close()
    return dict(row)


def update_pricelist_image_path(image_id: int, image_path: str) -> dict | None:
    """Spec 96 卡 410：替换例图——只更新 image_path（保持 id / sort_order 不变）。
    返回更新前的原行（供调用方清理旧文件）；记录不存在返回 None。"""
    conn = get_db()
    old = conn.execute(
        "SELECT * FROM pricelist_images WHERE id = ?", (image_id,)
    ).fetchone()
    if not old:
        conn.close()
        return None
    conn.execute(
        "UPDATE pricelist_images SET image_path = ? WHERE id = ?",
        (image_path, image_id))
    conn.commit()
    conn.close()
    return dict(old)


def reorder_pricelist_images(ids: list[int]) -> None:
    """例图拖拽排序：事务内按数组顺序写 sort_order（同项目内排序）。"""
    if not ids:
        return
    with transaction() as conn:
        for idx, img_id in enumerate(ids):
            conn.execute(
                "UPDATE pricelist_images SET sort_order = ? WHERE id = ?",
                (idx, img_id)
            )


def get_pricelist_meta(preset_id: int | None = None) -> dict:
    """价目表菜单元信息 {title, note}。

    多预设后：优先取 pricelist_presets.title/note（该预设行）；预设缺省或行不存在时
    回退 settings 键 pricelist_meta（旧数据兼容）。preset_id=None → 默认预设。
    """
    if preset_id is None:
        preset_id = get_default_pricelist_preset_id()
    p = get_pricelist_preset(preset_id)
    if p is not None:
        return {'title': p.get('title') or '', 'note': p.get('note') or ''}
    raw = get_all_settings().get('pricelist_meta', '')
    try:
        meta = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        logging.warning('pricelist_meta JSON 损坏，回退空值: %r', raw)
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return {'title': meta.get('title', ''), 'note': meta.get('note', '')}


# ═══════════════════════════════════════════════════════════
# Spec 23 小票打印机（草稿 / 模板 / 计算）
# ═══════════════════════════════════════════════════════════

# 草稿默认结构：meta 含 order_id 预留位（§3.9 订单快照挂载点，不消费）
DEFAULT_RECEIPT_META = {
    'shop_name': '', 'subtitle': '', 'order_no': '', 'order_date': '',
    'contact': '', 'footer': '感谢惠顾', 'multiplier': 1,
    # 2026-08-13 用户需求 2b：整单倍率行文案（mult_expr 的 {n} 为数值占位符）
    'mult_label': '倍率', 'mult_expr': '×{n}',
    # Spec 40（R15）：小票「制品」名称自定义（表头列名/空态/倍率行后缀三处客户可见输出）
    'item_label': '制品',
    'discount_type': 'none', 'discount_value': 0,  # Spec 24：双形态（amount 金额 / rate 中文折数）
    'deposit': 0, 'order_id': None,
}

# Spec 24：单品倍率快捷预设默认值（编辑页可增删改名改值）
DEFAULT_RECEIPT_MULT_PRESETS = [
    {'label': '商用', 'value': 2},
    {'label': '买断', 'value': 3},
]
DEFAULT_RECEIPT_STYLE = {
    'preset': 'list', 'paper': '#fdfcf8', 'ink': '#1a1a1a',
    'bg_path': '', 'image_path': '', 'image_mode': 'dither',
    # 2026-08-13 用户需求 3：footer 插图（总计与感谢语之间）
    'footer_image_path': '', 'footer_image_mode': 'color',
    'barcode': True, 'zigzag': True,
}


def default_receipt_draft() -> dict:
    """从未保存过的默认草稿：1 空行 + 默认 meta/style。"""
    return {
        'items': [{'name': '', 'price': 0, 'qty': 1, 'is_gift': False, 'extras': [],
                   'multiplier': 1, 'mult_label': '', 'discount_type': 'none', 'discount_value': 0}],
        'meta': dict(DEFAULT_RECEIPT_META),
        'style': dict(DEFAULT_RECEIPT_STYLE),
    }


def get_receipt_draft() -> dict:
    """读当前草稿：settings receipt_draft 键（meta+style）+ receipt_items 组装嵌套。

    从未保存过 → 默认 1 空行草稿；已保存过空票 → items 保持 []（区分依据 settings 键是否存在）。
    """
    raw = get_all_settings().get('receipt_draft', '')
    has_saved = bool(raw)
    meta, style = dict(DEFAULT_RECEIPT_META), dict(DEFAULT_RECEIPT_STYLE)
    if raw:
        try:
            saved = json.loads(raw)
            meta.update({k: v for k, v in (saved.get('meta') or {}).items()
                         if k in DEFAULT_RECEIPT_META})
            style.update({k: v for k, v in (saved.get('style') or {}).items()
                          if k in DEFAULT_RECEIPT_STYLE})
            # Spec 24 旧数据归一：旧 discount（金额）键 → discount_type='amount' + discount_value
            old_disc = (saved.get('meta') or {}).get('discount')
            if old_disc and meta.get('discount_type') == 'none':
                meta['discount_type'] = 'amount'
                meta['discount_value'] = float(old_disc or 0)
        except (TypeError, ValueError):
            logging.warning('receipt_draft JSON 损坏，回退默认值: %r', raw[:120])
    conn = get_db()
    rows = conn.execute("SELECT * FROM receipt_items ORDER BY sort_order, id").fetchall()
    conn.close()
    items = []
    mains = [r for r in rows if r['parent_id'] is None]
    for m in mains:
        extras = [{'name': c['name'], 'price': c['price'], 'qty': c['qty']}
                  for c in rows if c['parent_id'] == m['id']]
        items.append({'name': m['name'], 'price': m['price'], 'qty': m['qty'],
                      'is_gift': bool(m['is_gift']), 'extras': extras,
                      'multiplier': m['multiplier'], 'mult_label': m['mult_label'],
                      'discount_type': m['discount_type'], 'discount_value': m['discount_value']})
    if not items and not has_saved:
        items = default_receipt_draft()['items']
    return {'items': items, 'meta': meta, 'style': style}


def save_receipt_draft(draft: dict) -> None:
    """整票保存（D4）：事务内全删全插 receipt_items + settings 写 meta/style JSON。"""
    with transaction() as conn:
        conn.execute("DELETE FROM receipt_items")
        for idx, item in enumerate(draft.get('items') or []):
            cur = conn.execute(
                "INSERT INTO receipt_items (name, price, qty, parent_id, is_gift, "
                "multiplier, mult_label, discount_type, discount_value, sort_order) "
                "VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)",
                (item['name'], float(item.get('price') or 0), float(item.get('qty') or 1),
                 1 if item.get('is_gift') else 0,
                 float(item.get('multiplier') or 1), str(item.get('mult_label') or ''),
                 str(item.get('discount_type') or 'none'), float(item.get('discount_value') or 0),
                 idx))
            pid = cur.lastrowid
            for ex in item.get('extras') or []:
                conn.execute(
                    "INSERT INTO receipt_items (name, price, qty, parent_id, is_gift, sort_order) "
                    "VALUES (?, ?, ?, ?, 0, 0)",
                    (ex['name'], float(ex.get('price') or 0), float(ex.get('qty') or 1), pid))
        update_settings({'receipt_draft': json.dumps(
            {'meta': draft.get('meta') or {}, 'style': draft.get('style') or {}},
            ensure_ascii=False)}, conn=conn)


def calc_receipt_totals(items: list, meta: dict) -> dict:
    """Spec 24 冻结公式（与前端 receipt.js rcCalc 同口径）。

    单品小计 =（price×qty + Σextras）×单品倍率 ×单品折扣（amount 直减 / rate 中文折数/10）；
    赠品恒 0 不参与倍率折扣；合计 → ×meta.multiplier（作用于全部制品）→ −整体折扣 → −定金。
    返回 has_* 条件行开关。
    """
    total = 0.0
    for it in items:
        if it.get('is_gift'):
            continue
        subtotal = float(it.get('price') or 0) * float(it.get('qty') or 0)
        for ex in it.get('extras') or []:
            subtotal += float(ex.get('price') or 0) * float(ex.get('qty') or 0)
        subtotal *= float(it.get('multiplier') or 1)
        if it.get('discount_type') == 'amount':
            subtotal = max(0.0, subtotal - float(it.get('discount_value') or 0))
        elif it.get('discount_type') == 'rate':
            subtotal *= float(it.get('discount_value') or 0) / 10
        total += subtotal
    multiplier = float(meta.get('multiplier') or 1)
    disc_type = str(meta.get('discount_type') or 'none')
    disc_value = float(meta.get('discount_value') or 0)
    deposit = float(meta.get('deposit') or 0)
    multed = total * multiplier
    if disc_type == 'amount':
        grand = multed - disc_value
    elif disc_type == 'rate':
        grand = multed * disc_value / 10
    else:
        grand = multed
    return {'total': total, 'multed': multed, 'grand': grand,
            'balance': grand - deposit,
            'has_mult': multiplier != 1,
            'has_discount': disc_value > 0 and disc_type in ('amount', 'rate'),
            'has_deposit': deposit > 0}


def get_receipt_mult_presets() -> list[dict]:
    """Spec 24 单品倍率快捷预设（settings 键 receipt_mult_presets，损坏/缺失回退默认）。"""
    raw = get_all_settings().get('receipt_mult_presets', '')
    try:
        data = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        logging.warning('receipt_mult_presets JSON 损坏，回退默认: %r', raw[:120])
        data = None
    if not isinstance(data, list) or not data:
        return [dict(p) for p in DEFAULT_RECEIPT_MULT_PRESETS]
    out = []
    for p in data:
        if isinstance(p, dict) and str(p.get('label') or '').strip():
            try:
                out.append({'label': str(p['label']).strip()[:20], 'value': float(p.get('value') or 1)})
            except (TypeError, ValueError):
                continue
    return out or [dict(p) for p in DEFAULT_RECEIPT_MULT_PRESETS]


def save_receipt_mult_presets(presets: list[dict]) -> None:
    """保存单品倍率预设列表（整体覆盖）。"""
    update_settings({'receipt_mult_presets': json.dumps(presets or [], ensure_ascii=False)})


def list_receipt_templates() -> list[dict]:
    """模板列表（config_json 解析为 config 字段，损坏回退空 dict）。"""
    conn = get_db()
    rows = conn.execute("SELECT * FROM receipt_templates ORDER BY id DESC").fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d['config'] = json.loads(d.get('config_json') or '{}')
        except (TypeError, ValueError):
            logging.warning('receipt_template #%s config_json 损坏', d.get('id'))
            d['config'] = {}
        out.append(d)
    return out


def create_receipt_template(name: str, config: dict) -> int:
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO receipt_templates (name, config_json) VALUES (?, ?)",
        (name, json.dumps(config, ensure_ascii=False)))
    tid = cur.lastrowid
    conn.commit()
    conn.close()
    return tid


def get_receipt_template(tid: int):
    conn = get_db()
    row = conn.execute("SELECT * FROM receipt_templates WHERE id = ?", (tid,)).fetchone()
    conn.close()
    if not row:
        return None
    d = dict(row)
    try:
        d['config'] = json.loads(d.get('config_json') or '{}')
    except (TypeError, ValueError):
        d['config'] = {}
    return d


def delete_receipt_template(tid: int) -> bool:
    conn = get_db()
    cur = conn.execute("DELETE FROM receipt_templates WHERE id = ?", (tid,))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def receipt_bg_referenced(bg_basename: str) -> bool:
    """背景文件是否被任一模板 config_json 引用（§3.7 删前检查）。"""
    if not bg_basename:
        return False
    conn = get_db()
    row = conn.execute(
        "SELECT COUNT(*) FROM receipt_templates WHERE config_json LIKE ?",
        (f'%{bg_basename}%',)).fetchone()
    conn.close()
    return (row[0] or 0) > 0


# ═══════════════════════════════════════════════════════════
# Spec 48 阶段 0（卡 224）：费用调整 + 改期历史 —— 数据访问层
#
# D13「只加不改」：orders 表现有金额列一律不动，变更增量只落 order_fee_adjustments。
# 本阶段**不含任何金额公式改动**（公式扩展在阶段 1 / services/finance.py）。
# 状态机：planned → executed | cancelled；仅 executed 后续进入金额公式。
# ═══════════════════════════════════════════════════════════

# 枚举取值单一事实源（UI 下拉 / 后端校验 / 测试共用，禁止各处硬编码字面量）
FEE_ADJ_DIRECTIONS = ('add', 'sub')              # D5 双向：add 客户违约加钱 | sub 画师违约减钱
FEE_ADJ_TYPES = ('fixed', 'percent', 'gift')     # D6 三形式：定额 / 整单百分比折扣 / 赠图
FEE_ADJ_STATUSES = ('planned', 'executed', 'cancelled')
BREACH_PARTIES = ('client', 'artist')            # 违约方向：客户 / 画师

# UI 展示标签（与上方取值一一对应；模板经 _fee_adjustments_ctx 注入，勿在模板内硬编码）
FEE_ADJ_DIRECTION_LABELS = {'add': '客户违约 +', 'sub': '画师违约 −'}
FEE_ADJ_TYPE_LABELS = {'fixed': '定额', 'percent': '整单折扣', 'gift': '赠图'}
FEE_ADJ_STATUS_LABELS = {'planned': '计划中', 'executed': '已执行', 'cancelled': '已取消'}
BREACH_PARTY_LABELS = {'client': '客户', 'artist': '画师'}

# 两张表的建表语句（与 init_db 第三层新表层**逐字一致**，由
# tests/test_fee_adjustment_schema.py::test_ddl_constant_matches_init_db 守卫防漂移）。
# 用途：跨版本升级 / 重算等路径可能在建表层之前就触达金额计算，
# 按 Spec 43 §3.6「幂等收敛序列——任一起点都必须收敛到同一 schema」就地补建，
# 而非把「表缺失」静默当作「无费用调整」（禁静默降级）。
FEE_ADJ_TABLE_DDL = (
    """CREATE TABLE IF NOT EXISTS order_fee_adjustments (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id      INTEGER NOT NULL,
            direction     TEXT    NOT NULL,
            adjust_type   TEXT    NOT NULL,
            amount        REAL,
            rate          REAL,
            breach_party  TEXT,
            reason        TEXT,
            reschedule_id INTEGER,
            status        TEXT    NOT NULL DEFAULT 'planned',
            created_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            updated_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            sort_order    INTEGER,
            FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
        )""",
    "CREATE INDEX IF NOT EXISTS idx_fee_adj_order  ON order_fee_adjustments(order_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_fee_adj_rs     ON order_fee_adjustments(reschedule_id)",
    """CREATE TABLE IF NOT EXISTS order_reschedules (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id     INTEGER NOT NULL,
            old_deadline TEXT    NOT NULL,
            new_deadline TEXT    NOT NULL,
            reason       TEXT,
            breach_party TEXT,
            created_at   TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
        )""",
    "CREATE INDEX IF NOT EXISTS idx_resched_order ON order_reschedules(order_id)",
    """CREATE TABLE IF NOT EXISTS order_fee_adjustment_plans (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            adjustment_id INTEGER NOT NULL UNIQUE,   -- 一笔调整至多一条并入记录（幂等）
            order_id      INTEGER NOT NULL,
            plan_id       INTEGER NOT NULL,          -- 差额并入的尾款计划
            amount        REAL    NOT NULL,          -- 当前已并入该计划的差额（随调整金额同步）
            created_at    TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
            FOREIGN KEY(adjustment_id) REFERENCES order_fee_adjustments(id) ON DELETE CASCADE,
            FOREIGN KEY(plan_id) REFERENCES order_payment_plans(id) ON DELETE CASCADE
        )""",
    "CREATE INDEX IF NOT EXISTS idx_fee_adj_plan_order ON order_fee_adjustment_plans(order_id)",
)


def _ensure_fee_tables(conn) -> None:
    """幂等确保两张费用表存在（Spec 43 §3.6：任一起点收敛到同一 schema）。

    仅在表缺失时产生 DDL；表已存在时为一次 `sqlite_master` 查表，开销可忽略。
    """
    for stmt in FEE_ADJ_TABLE_DDL:
        conn.execute(stmt)


def _fee_adj_write_ctx(conn):
    """内部：费用调整写操作事务上下文 —— 传入连接则复用（不 commit/close），否则自开。"""
    return nullcontext(conn) if conn is not None else transaction()


def validate_fee_adjustment(data: dict) -> tuple:
    """校验并归一费用调整入参（D5 双向 × D6 三形式）。

    返回 `(True, 归一字段 dict)` / `(False, 原因)`。
    校验为**显式拒绝**而非静默纠偏（用户硬约束：禁静默降级）。

    形式与方向的合法组合：
    - `add` + `fixed`：客户违约追加的附加费（唯一加钱形式；百分比涨价语义不明，拒绝）。
    - `sub` + `fixed` / `percent` / `gift`：画师违约赔付的三种形式（D6）。
    - `gift` 仅 `sub` 方向（赠图是画师补偿，不存在「客户赠图加钱」）。
    """
    direction = str(data.get('direction') or '').strip()
    if direction not in FEE_ADJ_DIRECTIONS:
        return (False, f'调整方向非法：{direction!r}（应为 {" / ".join(FEE_ADJ_DIRECTIONS)}）')
    adjust_type = str(data.get('adjust_type') or '').strip()
    if adjust_type not in FEE_ADJ_TYPES:
        return (False, f'调整形式非法：{adjust_type!r}（应为 {" / ".join(FEE_ADJ_TYPES)}）')

    amount, rate = None, None
    if adjust_type == 'fixed':
        try:
            amount = round(float(data.get('amount')), 2)
        except (TypeError, ValueError):
            return (False, '定额金额无效')
        if not amount > 0:  # 0 / 负数 / NaN 均落入 False（not (NaN > 0) 为 True）
            return (False, '定额金额须大于 0')
    elif adjust_type == 'percent':
        if direction != 'sub':
            return (False, '百分比折扣仅适用于减钱方向（画师违约赔付）')
        try:
            rate = float(data.get('rate'))
        except (TypeError, ValueError):
            return (False, '折扣率无效')
        if not (0 < rate <= 1):  # NaN 落入 False（not (0 < NaN <= 1) 为 True）
            return (False, '折扣率须在 (0, 1] 区间')
    else:  # gift
        if direction != 'sub':
            return (False, '赠图仅适用于减钱方向（画师违约赔付）')
        # D6：赠图不生成排期单、不改金额，amount/rate 一律归 None

    party = str(data.get('breach_party') or '').strip() or None
    if party is not None and party not in BREACH_PARTIES:
        return (False, f'违约方向非法：{party!r}（应为 {" / ".join(BREACH_PARTIES)}）')

    status = str(data.get('status') or '').strip() or 'planned'
    if status not in FEE_ADJ_STATUSES:
        return (False, f'状态非法：{status!r}（应为 {" / ".join(FEE_ADJ_STATUSES)}）')

    return (True, {
        'direction': direction,
        'adjust_type': adjust_type,
        'amount': amount,
        'rate': rate,
        'breach_party': party,
        'reason': str(data.get('reason') or '').strip() or None,
        'reschedule_id': data.get('reschedule_id'),
        'status': status,
    })


def add_fee_adjustment(order_id: int, data: dict, conn=None) -> tuple:
    """新增一条费用调整。返回 `(True, 新记录 id)` / `(False, 原因)`。"""
    ok, fields = validate_fee_adjustment(data)
    if not ok:
        return (False, fields)
    with _fee_adj_write_ctx(conn) as c:
        _ensure_fee_tables(c)
        order = get_order(order_id, conn=c)
        if not order:
            return (False, '订单不存在')
        if fields['reschedule_id'] is not None:
            rs = c.execute(
                "SELECT id FROM order_reschedules WHERE id = ? AND order_id = ?",
                (fields['reschedule_id'], order_id)).fetchone()
            if not rs:
                return (False, '关联的改期记录不存在')
        cur = c.execute(
            "INSERT INTO order_fee_adjustments "
            "(order_id, direction, adjust_type, amount, rate, breach_party, reason, "
            " reschedule_id, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (order_id, fields['direction'], fields['adjust_type'], fields['amount'],
             fields['rate'], fields['breach_party'], fields['reason'],
             fields['reschedule_id'], fields['status']))
        new_id = cur.lastrowid
        # Spec 48 阶段 2 · 触点 f：金额重算 + 收款状态重判（同事务）
        if fields['status'] == _finance.FEE_ADJ_EXECUTED:
            _recalc_payment_state_fee_adjustment(order_id, c)
        # Spec 48 阶段 3 · G2-② = B：已执行「加钱」调整的差额并入尾款收款计划
        # （幂等增量同步；非加钱/未执行时目标额为 0，无历史并入即无操作）
        # Spec 71：折扣（sub × percent）也并入（负向）→ 约定合计 = 应收净额
        _sync_adjustment_plan_append(order_id, new_id,
                                     _fee_adj_plan_sync_target(fields, order), c)
    return (True, new_id)


def get_fee_adjustments(order_id: int, conn=None, status: str = None) -> list:
    """查询订单的费用调整明细；`status` 非空时按状态过滤（如只取 executed 进公式）。"""
    own = conn is None
    c = conn or get_db()
    try:
        _ensure_fee_tables(c)   # 幂等收敛：跨版本升级/重算路径可能先于建表层触达此处
        if status is not None:
            rows = c.execute(
                "SELECT * FROM order_fee_adjustments WHERE order_id = ? AND status = ? "
                "ORDER BY CASE WHEN sort_order IS NULL THEN 1 ELSE 0 END, sort_order ASC, id ASC",
                (order_id, status)).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM order_fee_adjustments WHERE order_id = ? "
                "ORDER BY CASE WHEN sort_order IS NULL THEN 1 ELSE 0 END, sort_order ASC, id ASC",
                (order_id,)).fetchall()
        res = [dict(r) for r in rows]
        if own:
            c.commit()          # 可能刚补建表，确保落盘
        return res
    finally:
        if own:
            c.close()


def get_fee_adjustment_summary(order_id: int, conn=None) -> dict:
    """本单**已执行**费用调整汇总（转发壳：实现见 services.finance.sum_adjustments）。

    返回 `{'add_fixed', 'sub_fixed', 'sub_rate'}`；UI 展示与统计取数共用本口径，
    杜绝页面层自行复算公式（口径唯一事实源原则）。
    """
    rows = get_fee_adjustments(order_id, conn=conn,
                               status=_finance.FEE_ADJ_EXECUTED)
    return _finance.sum_adjustments(rows)


def get_fee_adjustment(adj_id: int, conn=None):
    """按 id 取单条费用调整（不存在返回 None）。"""
    own = conn is None
    c = conn or get_db()
    try:
        _ensure_fee_tables(c)
        row = c.execute("SELECT * FROM order_fee_adjustments WHERE id = ?",
                        (adj_id,)).fetchone()
        return dict(row) if row else None
    finally:
        if own:
            c.close()


def update_fee_adjustment(adj_id: int, data: dict, conn=None) -> tuple:
    """修改费用调整（内容或状态）。返回 `(True, '')` / `(False, 原因)`。

    状态迁移：`planned → executed | cancelled`，`executed → cancelled`（撤销执行）；
    `cancelled` 为终态不可再改（防复活已取消的调整进入公式）。
    """
    with _fee_adj_write_ctx(conn) as c:
        old = get_fee_adjustment(adj_id, conn=c)
        if not old:
            return (False, '费用调整记录不存在')
        merged = dict(old)
        merged.update({k: v for k, v in data.items() if v is not None or k in data})
        ok, fields = validate_fee_adjustment(merged)
        if not ok:
            return (False, fields)
        if old['status'] == 'cancelled' and fields['status'] != 'cancelled':
            return (False, '已取消的调整不可恢复（终态）')
        c.execute(
            "UPDATE order_fee_adjustments SET direction = ?, adjust_type = ?, amount = ?, "
            "rate = ?, breach_party = ?, reason = ?, reschedule_id = ?, status = ?, "
            "updated_at = datetime('now','localtime') WHERE id = ?",
            (fields['direction'], fields['adjust_type'], fields['amount'], fields['rate'],
             fields['breach_party'], fields['reason'], fields['reschedule_id'],
             fields['status'], adj_id))
        # Spec 48 阶段 2 · 触点 f：涉及 executed 集合变化（新增执行 / 撤销执行 / 内容改动）
        # 均须重算金额并重判收款状态（同事务）
        if (old['status'] == _finance.FEE_ADJ_EXECUTED
                or fields['status'] == _finance.FEE_ADJ_EXECUTED):
            _recalc_payment_state_fee_adjustment(old['order_id'], c)
        # Spec 48 阶段 3 · G2-② = B：差额同步（追加 / 改额 / 撤回，幂等增量式——
        # 以 adjustment_id 唯一留痕为锚，只施加「新目标 − 已并入额」的差额）
        _sync_adjustment_plan_append(old['order_id'], adj_id,
                                     _fee_adj_plan_sync_target(fields,
                                         get_order(old['order_id'], conn=c)), c)
    return (True, '')


def delete_fee_adjustment(adj_id: int, conn=None) -> tuple:
    """删除费用调整记录。返回 `(True, '')` / `(False, 原因)`。"""
    with _fee_adj_write_ctx(conn) as c:
        old = get_fee_adjustment(adj_id, conn=c)
        if not old:
            return (False, '费用调整记录不存在')
        # Spec 48 阶段 3 · G2-② = B：先撤回差额并入，再删调整行。
        # 顺序不可换——order_fee_adjustment_plans 对 adjustment_id 是
        # ON DELETE CASCADE，删完调整行留痕即消失，无法按差额回退尾款计划。
        _sync_adjustment_plan_append(old['order_id'], adj_id, 0.0, c)
        c.execute("DELETE FROM order_fee_adjustments WHERE id = ?", (adj_id,))
        # Spec 48 阶段 2 · 触点 f：删除已执行调整同样改变金额口径
        if old['status'] == _finance.FEE_ADJ_EXECUTED:
            _recalc_payment_state_fee_adjustment(old['order_id'], c)
    return (True, '')


def add_reschedule(order_id: int, old_deadline: str, new_deadline: str,
                   reason: str = None, breach_party: str = None, conn=None) -> tuple:
    """记录一次改期（D9：每一次改期全部留痕，违约方向可追溯）。

    **只留痕、不改值**——调用方须在本函数成功后自行更新订单期限
    （「先留痕后改值」顺序由阶段 2 的改期统一入口固定）。
    返回 `(True, 新记录 id)` / `(False, 原因)`。
    """
    old_dl = str(old_deadline or '').strip()
    new_dl = str(new_deadline or '').strip()
    if not old_dl or not new_dl:
        return (False, '原期限与新期限均不可为空')
    party = str(breach_party or '').strip() or None
    if party is not None and party not in BREACH_PARTIES:
        return (False, f'违约方向非法：{party!r}（应为 {" / ".join(BREACH_PARTIES)}）')
    with _fee_adj_write_ctx(conn) as c:
        _ensure_fee_tables(c)
        order = get_order(order_id, conn=c)
        if not order:
            return (False, '订单不存在')
        cur = c.execute(
            "INSERT INTO order_reschedules (order_id, old_deadline, new_deadline, reason, "
            "breach_party) VALUES (?, ?, ?, ?, ?)",
            (order_id, old_dl, new_dl, str(reason or '').strip() or None, party))
        new_id = cur.lastrowid
    return (True, new_id)


def get_reschedules(order_id: int, conn=None) -> list:
    """查询订单的改期历史（按时间正序）。"""
    own = conn is None
    c = conn or get_db()
    try:
        _ensure_fee_tables(c)
        rows = c.execute(
            "SELECT * FROM order_reschedules WHERE order_id = ? ORDER BY id",
            (order_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        if own:
            c.close()


# ═══════════════════════════════════════════════════════════
# G2-② = B：已执行「加钱」调整的差额自动并入尾款收款计划（Spec 48 阶段 3）
#
# 四条硬约束（spec §5，用户 2026-10-14 裁决）：
#   1. 只追加、不重算 —— 仅改尾款计划的 amount，不动定金计划/已收金额/分期时间点；
#   2. 幂等 —— 以 adjustment_id 唯一记录已并入来源，重复执行不叠加；
#   3. 留痕 —— order_fee_adjustment_plans 记录 (adjustment_id, plan_id, amount)，
#      计划侧可显示差额来源（get_fee_adjustment_plan_links）；
#   4. D11 不破 —— 只改「应收计划额」，不生成任何收款流水。
#
# 适用范围（决策门 G2-② 的字面裁决范围）：仅 `direction='add'` 且
# `adjust_type='fixed'` 的**已执行**调整产生并入目标；画师赔付（sub 三形式）
# 不自动改动计划（spec 未裁决其差额去向，保守不猜，差额由 plans_gap 提示承接）。
# ═══════════════════════════════════════════════════════════

def _plan_net_ratio(order_id: int, conn) -> float:
    """内部：约定净额折算系数 = 应收净额 / 应报总额（无手续费时为 1.0）。

    平台手续费以「应报总额」(orders.discounted_income) 为基数计算，而约定合计应对齐
    「应收净额」(orders.actual_received = 应报总额 − 手续费)。故把基础稿费、定金或费用
    调整差额折算到约定时须乘本系数，使 Σ约定 ≡ 应收净额（plans_gap 归零）。
    应报总额 ≤ 0 或订单不存在时退化为 1.0（零基数不产生除零）。
    """
    row = conn.execute(
        "SELECT discounted_income, actual_received FROM orders WHERE id = ?",
        (order_id,)).fetchone()
    if not row:
        return 1.0
    reportable = float(row['discounted_income'] or 0)
    if reportable <= 0:
        return 1.0
    net = float(row['actual_received'] or 0)
    return round(max(0.0, net / reportable), 6)


def _fee_adj_plan_sync_target(fields: dict, order: dict | None = None) -> float:
    """内部：一笔费用调整当前应并入尾款计划的差额目标额。

    「已执行」下的**加钱（add × fixed）**与**折扣（sub × percent）**都产生并入目标：
      - 加钱：返回其金额（正值，并入）；其余（planned / cancelled）返回 0。
      - 折扣：返回**负值**（从尾款约定里扣），口径与 `calc_financials` 一致：
        `−round(基础折后 × sub_rate, 2)`，其中基础折后 = `income × (discount_pct or 100) / 100`
        （`discounted_income` 落库列是「应报总额」含调整，不能用它算）。
      - 赔付（sub × fixed、gift）不并入（维持现状，规则未采纳）。
    `order` 缺省时折扣目标无法计算、返回 0（兼容旧调用）。
    0 表示「不应存在于尾款计划中」，由同步函数按差额撤回（撤销执行或删除调整时自动回退）。
    """
    if fields.get('status') != _finance.FEE_ADJ_EXECUTED:
        return 0.0
    if fields.get('direction') == 'add' and fields.get('adjust_type') == 'fixed':
        return round(float(fields.get('amount') or 0), 2)
    if (fields.get('direction') == 'sub' and fields.get('adjust_type') == 'percent'
            and order is not None):
        rate = float(fields.get('rate') or 0)
        income = float(order.get('income') or 0)
        disc = order.get('discount_pct')
        # Spec 83：基础折后与 calc_financials 同源（含折扣取整方式）
        base = _finance.calc_discounted(income, disc, rounding=order.get('discount_rounding'))
        return -round(base * rate, 2)
    return 0.0


def _fee_adj_plan_net_delta(order_id: int, delta: float, conn) -> float:
    """内部：调整差额 Δ应报总额 对应的「应收净额」变动 = Δ应报总额 − Δ手续费。

    手续费以 `orders.discounted_income`（应报总额）为基数重算，故并入约定时须扣掉
    手续费增量；若订单填了「平台留档金额」(platform_amount > 0)，手续费基数固定为
    留档原值、不随调整变化，则 Δ手续费 = 0。无平台费率时直接返回 Δ应报总额。
    """
    d = round(float(delta or 0), 2)
    row = conn.execute(
        "SELECT source, platform_fee_pct, platform_amount, discounted_income "
        "FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not row or d == 0 or row['platform_fee_pct'] is None:
        return d
    try:
        pa = float(row['platform_amount']) if row['platform_amount'] not in (None, '') else None
    except (TypeError, ValueError):
        pa = None
    if pa is not None and pa > 0:
        return d
    fbase, fround = get_fee_rule_for_source(row['source'])
    pct = float(row['platform_fee_pct'] or 0)
    tier = get_fee_tier_for_source(row['source']) if fbase == FEE_BASE_TIER else None
    after = float(row['discounted_income'] or 0)
    before = after - d
    fee_after = _finance.calc_platform_fee(
        after, pct, fee_base=fbase, fee_rounding=fround, fee_tier=tier)
    fee_before = _finance.calc_platform_fee(
        before, pct, fee_base=fbase, fee_rounding=fround, fee_tier=tier)
    return round(d - (fee_after - fee_before), 2)


def _sync_adjustment_plan_append(order_id: int, adjustment_id: int,
                                 target: float, conn) -> str:
    """内部：将一笔调整的差额目标与尾款收款计划做**幂等增量同步**（G2-② = B）。

    `target` = 该调整当前应并入的金额（见 `_fee_adj_plan_sync_target`），记于
    `order_fee_adjustment_plans`（adjustment_id 唯一）作来源留痕；
    计划金额只施加本笔调整带来的**净额变动**（`target − Δ手续费`，见
    `_fee_adj_plan_net_delta`），不动其余计划、不吸收无关差额，保证幂等与 Σ约定 ≡ 应收净额。

    尾款计划选取：优先 `label='尾款'` 且 `status='pending'`；否则取录入顺序上
    最后一笔 pending 计划（id 最大）；无 pending 计划则跳过（差额由详情页
    plans_gap 提示承接，用户可自行安排）。
    尾款计划已核销（settled）：钱已收是事实 —— 追加场景跳过、撤回场景不减金额，
    仅清理留痕。

    本函数**不阻断调整主流程**：任何异常只记 warning 并返回说明（调整本身合法，
    差额未并入属可恢复的展示层问题，而非数据错误）。返回人类可读结果说明。
    """
    try:
        _ensure_fee_tables(conn)
        target = round(float(target), 2)
        link = conn.execute(
            "SELECT * FROM order_fee_adjustment_plans WHERE adjustment_id = ?",
            (adjustment_id,)).fetchone()
        current = round(float(link['amount']), 2) if link else 0.0
        delta = round(target - current, 2)
        if delta == 0 and link:
            return '幂等：差额无变化'
        if not link and delta == 0:
            return '无需并入（目标额为 0 且无历史并入）'
        # 净额口径（2026-12-23）：扣掉手续费随应报总额重算产生的增量，
        # 只把本笔调整的真实净额变动并入尾款，不动定金/其它计划。
        plan_delta = _fee_adj_plan_net_delta(order_id, delta, conn)

        if link:
            plan_id = link['plan_id']
        else:
            # Spec 87：优先并入 plan_kind='balance' 的待核销约定；没有则取最后一笔待核销
            # （老数据 plan_kind 为 NULL 时，按 _split_plan_rows 的 label 兼容识别尾款）
            pend = [dict(r) for r in conn.execute(
                "SELECT id, label, plan_kind FROM order_payment_plans "
                "WHERE order_id = ? AND status = 'pending' ORDER BY id DESC",
                (order_id,)).fetchall()]
            if not pend:
                return '无待核销收款计划，差额未自动并入（由 plans_gap 提示承接）'
            _dep, bal_row, _cust = _split_plan_rows(pend)
            plan_id = bal_row['id'] if bal_row else pend[0]['id']

        plan = conn.execute(
            "SELECT id, amount, status FROM order_payment_plans WHERE id = ?",
            (plan_id,)).fetchone()
        if not plan:
            # 计划已被用户删除：清理失效留痕，差额交由 plans_gap 提示
            if link:
                conn.execute(
                    "DELETE FROM order_fee_adjustment_plans WHERE adjustment_id = ?",
                    (adjustment_id,))
            return f'尾款计划 {plan_id} 已不存在，留痕已清理'
        if plan['status'] != 'pending':
            # 已核销：钱已收是事实，金额不动；仅解除留痕（撤回场景）
            if link:
                conn.execute(
                    "DELETE FROM order_fee_adjustment_plans WHERE adjustment_id = ?",
                    (adjustment_id,))
            return '尾款计划已核销，金额不动（仅解除留痕）'

        new_amount = round(float(plan['amount']) + plan_delta, 2)
        if new_amount < 0:   # 兜底：计划金额不得为负（理论上 plan_delta 不会超过已并入额）
            new_amount = 0.0
        conn.execute("UPDATE order_payment_plans SET amount = ? WHERE id = ?",
                     (new_amount, plan_id))
        if link:
            if float(target) == 0:
                # 目标额为 0（撤销执行/删除调整）：差额已撤回，留痕随之清除
                conn.execute(
                    "DELETE FROM order_fee_adjustment_plans WHERE adjustment_id = ?",
                    (adjustment_id,))
            else:
                conn.execute(
                    "UPDATE order_fee_adjustment_plans SET amount = ?, plan_id = ?, "
                    "created_at = datetime('now','localtime') WHERE adjustment_id = ?",
                    (float(target), plan_id, adjustment_id))
        elif float(target) != 0:
            conn.execute(
                "INSERT INTO order_fee_adjustment_plans "
                "(adjustment_id, order_id, plan_id, amount) VALUES (?, ?, ?, ?)",
                (adjustment_id, order_id, plan_id, float(target)))
        return f'尾款计划 {plan_id} 差额 {plan_delta:+.2f} → {new_amount:.2f}'
    except Exception as e:   # 不阻断调整主流程（显式记 warning，禁静默）
        logger.warning('G2-② 差额同步异常（订单 %s 调整 %s 目标 %s）：%s',
                       order_id, adjustment_id, target, e)
        return f'差额同步异常：{e}'


def get_fee_adjustment_plan_links(order_id: int, conn=None) -> list:
    """本单差额并入留痕（G2-② 约束 3：计划侧可显示差额来源）。

    返回按计划聚合的列表：`[{plan_id, entries: [{adjustment_id, amount, reason,
    adjust_type, direction}]}]`；UI 在计划行内标注「含违约加价」及其来源调整。
    """
    own = conn is None
    c = conn or get_db()
    try:
        _ensure_fee_tables(c)
        rows = c.execute(
            "SELECT l.plan_id, l.adjustment_id, l.amount, "
            "       a.reason, a.adjust_type, a.direction, a.status "
            "FROM order_fee_adjustment_plans l "
            "JOIN order_fee_adjustments a ON a.id = l.adjustment_id "
            "WHERE l.order_id = ? ORDER BY l.id", (order_id,)).fetchall()
    finally:
        if own:
            c.close()
    out: dict[int, dict] = {}
    for r in rows:
        bucket = out.setdefault(r['plan_id'], {'plan_id': r['plan_id'], 'entries': []})
        bucket['entries'].append({
            'adjustment_id': r['adjustment_id'],
            'amount': round(float(r['amount']), 2),
            'reason': r['reason'],
            'adjust_type': r['adjust_type'],
            'direction': r['direction'],
            'status': r['status'],
        })
    return list(out.values())


def order_net_receivable(order_id: int, conn=None) -> float:
    """订单应收净额 —— 页面层**派生计算**（待收/差额/提示）的取数入口，口径经
    `services.stats` CALIBER 守护（详情页财务栅格直接渲染订单行存储列，不属派生计算）。

    Spec 48 起 `orders.actual_received` = 应报总额 − 手续费，**已含已执行费用调整**
    （触点 f 重算后即时生效；INV-1：≡ `discounted_income − platform_fee`）。
    页面层不得自行复算或改写该口径（Spec 47 唯一事实源原则）；口径未登记时
    `caliber()` 直接抛 KeyError，运行期暴露漂移而非静默出错数。
    """
    _stats.caliber('net_receivable')   # 契约守卫
    own = conn is None
    c = conn or get_db()
    try:
        # Spec 58：已删订单的应收视为 0（口径 1）
        row = c.execute(f"SELECT actual_received FROM orders "
                        f"WHERE id = ? AND {alive_orders_sql()}",
                        (order_id,)).fetchone()
        return round(float(row['actual_received'] or 0), 2) if row else 0.0
    finally:
        if own:
            c.close()


# ═══════════════════════════════════════════════════════════
# 自动初始化
# ═══════════════════════════════════════════════════════════

if __name__ == '__main__':
    init_db()
    print("数据库初始化完成！")
