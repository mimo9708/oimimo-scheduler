# -*- coding: utf-8 -*-
"""数据迁移包服务（Spec 66）。

本模块为**数据 I/O 服务**（区别于 finance 等纯逻辑服务），需要访问数据库与文件系统。
依赖方向：app → services.migration → db；db.py 不反向 import 本模块，无循环。

迁移包 = 单个 zip（扩展名 .oimimo），内含 manifest.json + orders.db + uploads/ 全部图片。
图片路径在包内保持相对结构（uploads/...），落地后无需改写，天然无损。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import zipfile
from datetime import datetime

import db  # noqa: F401  数据 I/O 服务，访问 DB_PATH / copy_db_file / get_db

MIGRATION_SUFFIX = '.oimimo'


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 16), b''):
            h.update(chunk)
    return h.hexdigest()


def _collect_upload_files(upload_dir: str) -> list[tuple[str, str]]:
    """遍历 upload_dir，返回按相对路径排序的 [(rel, abs)]，rel 用 / 分隔。"""
    result: list[tuple[str, str]] = []
    if not os.path.isdir(upload_dir):
        return result
    for root, _dirs, files in os.walk(upload_dir):
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, upload_dir).replace(os.sep, '/')
            result.append((rel, full))
    result.sort(key=lambda x: x[0])
    return result


def export_package(target_path: str, upload_dir: str, app_version: str):
    """导出迁移包到 target_path（只读，不影响现库）。

    返回 (ok, message_or_path, stats)；stats 含 orders/customers/images/total_bytes/path。
    """
    db_path = db.DB_PATH
    if not os.path.isfile(db_path):
        return (False, '数据库文件不存在', {})

    files = _collect_upload_files(upload_dir)
    files_manifest: list[dict] = []
    image_count = 0
    total_bytes = 0
    for rel, full in files:
        try:
            h = _sha256_file(full)
            sz = os.path.getsize(full)
        except OSError:
            continue
        files_manifest.append({'path': 'uploads/' + rel, 'sha256': h, 'size': sz})
        image_count += 1
        total_bytes += sz

    target_path = os.path.abspath(target_path)
    os.makedirs(os.path.dirname(target_path), exist_ok=True)

    stats: dict = {}
    with tempfile.TemporaryDirectory(prefix='oimimo-mig-') as tmp:
        db_snapshot = os.path.join(tmp, 'orders.db')
        db.copy_db_file(db_path, db_snapshot)
        db_hash = _sha256_file(db_snapshot)

        conn = sqlite3.connect(f'file:{db_snapshot}?mode=ro', uri=True)
        try:
            qc = conn.execute('PRAGMA quick_check').fetchall()
            orders = conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0]
            customers = conn.execute('SELECT COUNT(*) FROM customers').fetchone()[0]
        finally:
            conn.close()
        db_quick_check = 'ok' if len(qc) == 1 and str(qc[0][0]).lower() == 'ok' else 'fail'

        manifest = {
            'app_version': app_version,
            'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'db_sha256': db_hash,
            'db_quick_check': db_quick_check,
            'image_count': image_count,
            'total_bytes': total_bytes,
            'files': files_manifest,
        }
        with open(os.path.join(tmp, 'manifest.json'), 'w', encoding='utf-8') as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

        with zipfile.ZipFile(target_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.write(os.path.join(tmp, 'manifest.json'), 'manifest.json')
            zf.write(db_snapshot, 'orders.db')
            for rel, full in files:
                zf.write(full, 'uploads/' + rel)

        stats = {
            'orders': orders,
            'customers': customers,
            'images': image_count,
            'total_bytes': total_bytes,
            'path': target_path,
        }

    return (True, target_path, stats)


# ── 导入 ──────────────────────────────────────────────────

def _version_tuple(v):
    try:
        return tuple(int(x) for x in str(v).split('.'))
    except (ValueError, AttributeError):
        return ()


def _validate_manifest(pkg_dir: str, app_version: str) -> tuple[bool, str, dict]:
    """读 manifest 并校验版本（目标 >= 源）。返回 (ok, err, manifest)。"""
    mp = os.path.join(pkg_dir, 'manifest.json')
    if not os.path.isfile(mp):
        return (False, '迁移包缺少 manifest.json', {})
    try:
        with open(mp, 'r', encoding='utf-8') as f:
            manifest = json.load(f)
    except (OSError, ValueError) as e:
        return (False, 'manifest.json 无法解析：' + str(e), {})
    src_v = _version_tuple(manifest.get('app_version'))
    dst_v = _version_tuple(app_version)
    if src_v and dst_v and src_v > dst_v:
        return (False, f'迁移包版本（{manifest.get("app_version")}）高于当前版本（{app_version}），请先升级本机应用', manifest)
    return (True, '', manifest)


def _validate_sqlite_quick_check(path: str) -> bool:
    try:
        conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        rows = conn.execute('PRAGMA quick_check').fetchall()
        conn.close()
        return len(rows) == 1 and str(rows[0][0]).lower() == 'ok'
    except sqlite3.Error:
        return False


def _check_package_consistency(pkg_dir: str, manifest: dict) -> tuple[bool, str]:
    """校验：db quick_check + 逐文件 sha256 + 库引用图片都在包内。返回 (ok, err)。"""
    db_file = os.path.join(pkg_dir, 'orders.db')
    if not os.path.isfile(db_file):
        return (False, '迁移包缺少 orders.db')
    if not _validate_sqlite_quick_check(db_file):
        return (False, '迁移包数据库完整性校验未通过')

    # 逐文件 sha256
    name_to_sha = {f['path']: f['sha256'] for f in manifest.get('files', [])}
    for rel, sha in name_to_sha.items():
        full = os.path.join(pkg_dir, rel.replace('/', os.sep))
        if not os.path.isfile(full):
            return (False, f'迁移包缺少文件：{rel}')
        if _sha256_file(full) != sha:
            return (False, f'迁移包文件校验和不符：{rel}')

    # 库引用的图片都在包内
    conn = sqlite3.connect(f'file:{db_file}?mode=ro', uri=True)
    try:
        refs = set()
        for sql, col in (
            ('SELECT image_path FROM orders WHERE image_path IS NOT NULL AND image_path != ""', 'image_path'),
            ('SELECT image_path FROM order_images WHERE image_path IS NOT NULL AND image_path != ""', 'image_path'),
            ('SELECT image_path FROM pricelist_images WHERE image_path IS NOT NULL AND image_path != ""', 'image_path'),
        ):
            try:
                for r in conn.execute(sql).fetchall():
                    refs.add(r[0])
            except sqlite3.Error:
                pass  # 表可能不存在（旧包），跳过
        missing = [p for p in refs if not os.path.isfile(os.path.join(pkg_dir, 'uploads', p.replace('/', os.sep)))]
    finally:
        conn.close()
    if missing:
        return (False, f'迁移包不完整，缺少 {len(missing)} 张被引用的图片（如 {missing[0]}）')
    return (True, '')


def _replace_package(pkg_db: str, pkg_uploads: str, upload_dir: str) -> tuple[bool, str]:
    """覆盖式：保护性备份现库与现图片 → 原子替换 → init_db；失败回滚。"""
    import shutil

    db_path = db.DB_PATH
    db_dir = os.path.dirname(os.path.abspath(db_path))
    protective_db = None
    protective_uploads = None

    try:
        # 保护性备份 db
        if os.path.isfile(db_path):
            fd, protective_db = tempfile.mkstemp(dir=db_dir, prefix='.migprotect_', suffix='.db')
            os.close(fd)
            db.copy_db_file(db_path, protective_db)
        # 保护性备份 uploads
        if os.path.isdir(upload_dir):
            protective_uploads = tempfile.mkdtemp(prefix='.migprotect_upl_')
            shutil.copytree(upload_dir, os.path.join(protective_uploads, 'uploads'), dirs_exist_ok=True)

        # 替换 db（copy 到同目录临时文件 + os.replace + 清边车）
        fd, tmp_db = tempfile.mkstemp(dir=db_dir, prefix='.migrestore_', suffix='.db')
        os.close(fd)
        shutil.copy2(pkg_db, tmp_db)
        os.replace(tmp_db, db_path)

        # 替换 uploads
        if os.path.isdir(upload_dir):
            shutil.rmtree(upload_dir)
        if pkg_uploads and os.path.isdir(pkg_uploads):
            shutil.copytree(pkg_uploads, upload_dir)

        db.init_db()
        db._invalidate_choices_cache()
        db._invalidate_stage_flows_cache()
        return (True, '覆盖导入成功')
    except Exception as e:
        # 回滚 db
        if protective_db and os.path.isfile(protective_db):
            try:
                fd, tmp_back = tempfile.mkstemp(dir=db_dir, prefix='.migback_', suffix='.db')
                os.close(fd)
                shutil.copy2(protective_db, tmp_back)
                os.replace(tmp_back, db_path)
            except OSError:
                pass
        # 回滚 uploads
        if protective_uploads:
            try:
                if os.path.isdir(upload_dir):
                    shutil.rmtree(upload_dir, ignore_errors=True)
                src_upl = os.path.join(protective_uploads, 'uploads')
                if os.path.isdir(src_upl):
                    shutil.copytree(src_upl, upload_dir, dirs_exist_ok=True)
            except OSError:
                pass
        try:
            db.init_db()
        except Exception:
            pass
        return (False, f'覆盖导入失败，已自动回滚：{e}')
    finally:
        for p in (protective_db,):
            if p:
                for side in (p, p + '-wal', p + '-shm'):
                    try:
                        if os.path.exists(side):
                            os.remove(side)
                    except OSError:
                        pass
        if protective_uploads:
            shutil.rmtree(protective_uploads, ignore_errors=True)


def import_package(package_path: str, upload_dir: str, app_version: str, mode: str = 'replace'):
    """导入迁移包。mode='replace'（覆盖）或 'merge'（合并）。

    返回 (ok, message, stats)。失败时现库与现图片零改动。
    """
    import shutil

    if not os.path.isfile(package_path):
        return (False, '迁移包文件不存在', {})

    with tempfile.TemporaryDirectory(prefix='oimimo-imp-') as tmp:
        try:
            with zipfile.ZipFile(package_path) as zf:
                zf.extractall(tmp)
        except (zipfile.BadZipFile, OSError) as e:
            return (False, '迁移包无法解压或已损坏：' + str(e), {})

        ok, err, manifest = _validate_manifest(tmp, app_version)
        if not ok:
            return (False, err, {})

        ok, err = _check_package_consistency(tmp, manifest)
        if not ok:
            return (False, err, {})

        pkg_db = os.path.join(tmp, 'orders.db')
        pkg_uploads = os.path.join(tmp, 'uploads')

        if mode == 'replace':
            ok, msg = _replace_package(pkg_db, pkg_uploads, upload_dir)
            return (ok, msg, {'mode': 'replace'})
        elif mode == 'merge':
            return _merge_package(pkg_db, pkg_uploads, upload_dir)
        return (False, '未知导入模式', {})


def _rewrite_order_path(path, old_id, new_id):
    """把图片路径中的 orders/<old_id>/ 段替换为 orders/<new_id>/。"""
    if not path:
        return path
    return path.replace(f'orders/{old_id}/', f'orders/{new_id}/')


def _copy_order_images_dir(pkg_uploads, upload_dir, old_id, new_id, copied_dirs):
    """复制订单图片目录 orders/<old_id>/ → orders/<new_id>/，记录已复制目录供失败清理。"""
    import shutil
    src = os.path.join(pkg_uploads, 'orders', str(old_id))
    if not os.path.isdir(src):
        return
    dst = os.path.join(upload_dir, 'orders', str(new_id))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    copied_dirs.append(dst)


_CUSTOMER_COLS = ('name', 'platform_url', 'former_names', 'preferences', 'notes',
                  'tags', 'total_spent', 'purchase_count', 'created_at', 'updated_at')

_ORDER_COLS = ('id', 'customer_id', 'project_name', 'source', 'is_commercial',
               'commission_type', 'current_stage', 'ddl_status', 'deposit', 'balance',
               'platform_fee', 'platform_fee_pct', 'income', 'actual_received',
               'payment_status', 'is_archived', 'is_repeat', 'repeat_count', 'notes',
               'custom_color', 'platform_url', 'page_deadline', 'image_url', 'image_path',
               'has_image', 'completed_at', 'is_overdue', 'estimated_hours', 'work_hours',
               'exclude_hourly', 'scheduled_start', 'scheduled_end', 'sort_order',
               'stage_flow', 'payment_mode', 'created_at', 'updated_at')


def _merge_package(pkg_db: str, pkg_uploads: str, upload_dir: str):
    """合并式：把包内活跃订单追加进现库，多级 ID 重映射；事务内完成，失败回滚。"""
    import shutil

    src = sqlite3.connect(f'file:{pkg_db}?mode=ro', uri=True)
    src.row_factory = sqlite3.Row

    src_customers = src.execute('SELECT * FROM customers').fetchall()
    src_orders = src.execute('SELECT * FROM orders WHERE is_archived=0').fetchall()
    active_ids = {r['id'] for r in src_orders}
    src_images = [r for r in src.execute('SELECT * FROM order_images').fetchall()
                  if r['order_id'] in active_ids]
    src_payments = [r for r in src.execute('SELECT * FROM order_payments').fetchall()
                    if r['order_id'] in active_ids]
    src_plans = [r for r in src.execute('SELECT * FROM order_payment_plans').fetchall()
                 if r['order_id'] in active_ids]
    src_reschedules = [r for r in src.execute('SELECT * FROM order_reschedules').fetchall()
                       if r['order_id'] in active_ids]
    src_adjustments = [r for r in src.execute('SELECT * FROM order_fee_adjustments').fetchall()
                       if r['order_id'] in active_ids]
    src_adj_plans = [r for r in src.execute('SELECT * FROM order_fee_adjustment_plans').fetchall()
                     if r['order_id'] in active_ids]
    src_choice = src.execute(
        "SELECT * FROM choice_items WHERE kind IN ('source','commission_type')").fetchall()

    copied_dirs: list[str] = []

    try:
        with db.transaction() as conn:
            # 1. 客户按 name 去重
            cust_map: dict[int, int] = {}
            for r in src_customers:
                existing = conn.execute(
                    'SELECT id FROM customers WHERE name=?', (r['name'],)).fetchone()
                if existing:
                    cust_map[r['id']] = existing[0]
                else:
                    cur = conn.execute(
                        'INSERT INTO customers (%s) VALUES (%s)'
                        % (','.join(_CUSTOMER_COLS), ','.join('?' * len(_CUSTOMER_COLS))),
                        tuple(r[c] for c in _CUSTOMER_COLS))
                    cust_map[r['id']] = cur.lastrowid

            # 2. 来源/类别按 (kind, code) 去重
            _src_cols = set(src_choice[0].keys()) if src_choice else set()
            for r in src_choice:
                exists = conn.execute(
                    'SELECT id FROM choice_items WHERE kind=? AND code=?',
                    (r['kind'], r['code'])).fetchone()
                if not exists:
                    # Spec 82：旧迁移包可能无 fee_preset / fee_tier_json 列 → 容错取空串
                    _fp = r['fee_preset'] if 'fee_preset' in _src_cols else ''
                    _ft = r['fee_tier_json'] if 'fee_tier_json' in _src_cols else ''
                    conn.execute(
                        'INSERT INTO choice_items (kind, code, label, is_platform, '
                        'default_fee_pct, sort_order, is_builtin, fee_base, fee_rounding, '
                        'fee_preset, fee_tier_json, '
                        'created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (r['kind'], r['code'], r['label'], r['is_platform'],
                         r['default_fee_pct'], r['sort_order'], r['is_builtin'],
                         r['fee_base'], r['fee_rounding'], _fp, _ft,
                         r['created_at'], r['updated_at']))

            # 3. 订单：新 id + customer 映射 + 图片路径重写 + 图片目录复制
            max_id = conn.execute('SELECT COALESCE(MAX(id),0) FROM orders').fetchone()[0]
            order_map: dict[int, int] = {}
            for r in src_orders:
                max_id += 1
                new_id = max_id
                order_map[r['id']] = new_id
                vals = []
                for c in _ORDER_COLS:
                    if c == 'id':
                        vals.append(new_id)
                    elif c == 'customer_id':
                        vals.append(cust_map.get(r['customer_id']))
                    elif c == 'image_path':
                        vals.append(_rewrite_order_path(r['image_path'], r['id'], new_id))
                    elif c == 'image_url':
                        vals.append(_rewrite_order_path(r['image_url'], r['id'], new_id))
                    else:
                        vals.append(r[c])
                conn.execute(
                    'INSERT INTO orders (%s) VALUES (%s)'
                    % (','.join(_ORDER_COLS), ','.join('?' * len(_ORDER_COLS))),
                    tuple(vals))
                _copy_order_images_dir(pkg_uploads, upload_dir, r['id'], new_id, copied_dirs)

            # 4. 多图
            for r in src_images:
                new_oid = order_map.get(r['order_id'])
                if new_oid is None:
                    continue
                conn.execute(
                    'INSERT INTO order_images (order_id, image_url, image_path, sort_order, '
                    'show_in_gallery, created_at) VALUES (?,?,?,?,?,?)',
                    (new_oid, _rewrite_order_path(r['image_url'], r['order_id'], new_oid),
                     _rewrite_order_path(r['image_path'], r['order_id'], new_oid),
                     r['sort_order'], r['show_in_gallery'], r['created_at']))

            # 5. 收款流水
            for r in src_payments:
                new_oid = order_map.get(r['order_id'])
                if new_oid is None:
                    continue
                conn.execute(
                    'INSERT INTO order_payments (order_id, paid_at, amount, note, created_at) '
                    'VALUES (?,?,?,?,?)',
                    (new_oid, r['paid_at'], r['amount'], r['note'], r['created_at']))

            # 6. 收款约定
            plan_map: dict[int, int] = {}
            for r in src_plans:
                new_oid = order_map.get(r['order_id'])
                if new_oid is None:
                    continue
                cur = conn.execute(
                    'INSERT INTO order_payment_plans (order_id, label, amount, expected_month, '
                    'status, settled_at, created_at) VALUES (?,?,?,?,?,?,?)',
                    (new_oid, r['label'], r['amount'], r['expected_month'], r['status'],
                     r['settled_at'], r['created_at']))
                plan_map[r['id']] = cur.lastrowid

            # 7. 改期记录
            resched_map: dict[int, int] = {}
            for r in src_reschedules:
                new_oid = order_map.get(r['order_id'])
                if new_oid is None:
                    continue
                cur = conn.execute(
                    'INSERT INTO order_reschedules (order_id, old_deadline, new_deadline, '
                    'reason, breach_party, created_at) VALUES (?,?,?,?,?,?)',
                    (new_oid, r['old_deadline'], r['new_deadline'], r['reason'],
                     r['breach_party'], r['created_at']))
                resched_map[r['id']] = cur.lastrowid

            # 8. 费用调整
            adj_map: dict[int, int] = {}
            for r in src_adjustments:
                new_oid = order_map.get(r['order_id'])
                if new_oid is None:
                    continue
                new_rid = resched_map.get(r['reschedule_id']) if r['reschedule_id'] else None
                cur = conn.execute(
                    'INSERT INTO order_fee_adjustments (order_id, direction, adjust_type, '
                    'amount, rate, breach_party, reason, reschedule_id, status, created_at, '
                    'updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                    (new_oid, r['direction'], r['adjust_type'], r['amount'], r['rate'],
                     r['breach_party'], r['reason'], new_rid, r['status'], r['created_at'],
                     r['updated_at']))
                adj_map[r['id']] = cur.lastrowid

            # 9. 调整并入计划
            for r in src_adj_plans:
                new_oid = order_map.get(r['order_id'])
                new_adj = adj_map.get(r['adjustment_id'])
                new_plan = plan_map.get(r['plan_id'])
                if new_oid is None or new_adj is None or new_plan is None:
                    continue
                conn.execute(
                    'INSERT INTO order_fee_adjustment_plans (adjustment_id, order_id, plan_id, '
                    'amount, created_at) VALUES (?,?,?,?,?)',
                    (new_adj, new_oid, new_plan, r['amount'], r['created_at']))

        return (True, f'合并导入成功：新增 {len(order_map)} 单',
                {'mode': 'merge', 'orders': len(order_map), 'customers': len(cust_map)})
    except Exception as e:
        for d in copied_dirs:
            shutil.rmtree(d, ignore_errors=True)
        return (False, f'合并导入失败，已回滚：{e}', {})
    finally:
        src.close()
