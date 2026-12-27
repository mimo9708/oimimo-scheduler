# -*- coding: utf-8 -*-
"""使用习惯备份服务（Spec 67）。

导出/导入「使用习惯」：settings 习惯键 + choice_items 自定义列表 + localStorage 偏好。
localStorage 部分由前端收集/回写，本模块只负责 settings 与 choice_items。

明确排除（不备份）：feed_token（安全敏感）、feed_enabled、backup_dir（设备相关路径）、
theme_err / palette_err（错误回显临时键）。
"""
from __future__ import annotations

import db

# settings 习惯键：前缀匹配（主题色/着色/配色预设/阶段配色兼容键）+ 精确键
# 2026-12-28 补齐：stage_ 是 cal_stage_<code> 的旧版阶段配色兼容键（app.py:480 仍有 fallback 读取）；
# active_custom_theme（当前激活的自定义主题 id）、calendar_color_mode（着色模式）同属使用习惯。
PREF_KEY_PREFIXES = ('theme_', 'cal_', 'palette_', 'stage_')
PREF_KEY_EXACT = (
    'font_size', 'font_family', 'detail_hidden_fields', 'custom_themes',
    'shortcuts', 'shortcuts_json', 'income_layout', 'workday_hours',
    'hourly_rate_enabled', 'stats_lab_presets', 'recycle_bin_retention_days',
    'payment_outstanding_card', 'stage_flows', 'vip_discount_presets', 'vip_discount_rounding',
    'display_schemes',
    # Spec 92：云端 AI 的开关与默认方式是非敏感偏好，随使用习惯导出；
    # 密钥/接口地址/模型属云端凭据，一律排除（见 PREF_EXCLUDE_KEYS）。
    'ai_fill_enabled', 'ai_fill_default_mode',
    # 2026-12-28 补齐：当前激活的自定义主题 + 日历着色模式
    'active_custom_theme', 'calendar_color_mode',
)
# Spec 92：云端 AI 凭据与既有敏感键一并排除，不随「使用习惯导出」外传
# （密钥/接口地址/模型仍随「迁移包」整库快照换机）。
PREF_EXCLUDE_KEYS = {'feed_token', 'feed_enabled', 'backup_dir', 'theme_err', 'palette_err',
                     'ai_fill_api_key', 'ai_fill_api_url', 'ai_fill_model'}

CHOICE_KINDS = ('source', 'commission_type')


def _is_pref_key(key: str) -> bool:
    if key in PREF_EXCLUDE_KEYS:
        return False
    if key.startswith(PREF_KEY_PREFIXES):
        return True
    return key in PREF_KEY_EXACT


def export_preferences() -> dict:
    """读 settings 习惯键 + choice_items 自定义列表，返回 dict。只读。"""
    all_settings = db.get_all_settings()
    settings = {k: v for k, v in all_settings.items() if _is_pref_key(k)}
    conn = db.get_db()
    try:
        rows = conn.execute(
            'SELECT kind, code, label, is_platform, default_fee_pct, sort_order, '
            'is_builtin, fee_base, fee_rounding, fee_preset, fee_tier_json '
            'FROM choice_items WHERE kind IN (?, ?)',
            CHOICE_KINDS).fetchall()
    finally:
        conn.close()
    choice_items = [dict(r) for r in rows]
    return {'settings': settings, 'choice_items': choice_items}


def import_preferences(payload: dict) -> tuple[bool, str]:
    """写入 settings 习惯键 + 重建 choice_items（事务，失败整体回滚）。

    payload: {'settings': {...}, 'choice_items': [...]}。返回 (ok, message)。
    """
    settings: dict[str, str] = {}
    for k, v in (payload.get('settings') or {}).items():
        if _is_pref_key(k) and isinstance(v, str):
            settings[k] = v

    choice_items = []
    for item in (payload.get('choice_items') or []):
        if not isinstance(item, dict):
            continue
        if item.get('kind') not in CHOICE_KINDS or not item.get('code') or not item.get('label'):
            continue
        choice_items.append(item)

    try:
        with db.transaction() as conn:
            if settings:
                db.update_settings(settings, conn=conn)
            for item in choice_items:
                conn.execute(
                    'INSERT INTO choice_items (kind, code, label, is_platform, default_fee_pct, '
                    'sort_order, is_builtin, fee_base, fee_rounding, fee_preset, fee_tier_json) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?) '
                    'ON CONFLICT(kind, code) DO UPDATE SET label=excluded.label, '
                    'is_platform=excluded.is_platform, default_fee_pct=excluded.default_fee_pct, '
                    'sort_order=excluded.sort_order, is_builtin=excluded.is_builtin, '
                    'fee_base=excluded.fee_base, fee_rounding=excluded.fee_rounding, '
                    'fee_preset=excluded.fee_preset, fee_tier_json=excluded.fee_tier_json',
                    (item.get('kind'), item.get('code'), item.get('label'),
                     int(item.get('is_platform', 0) or 0),
                     float(item.get('default_fee_pct', 5.0) or 5.0),
                     int(item.get('sort_order', 0) or 0),
                     int(item.get('is_builtin', 0) or 0),
                     item.get('fee_base') or 'gross',
                     item.get('fee_rounding') or 'cent2',
                     item.get('fee_preset') or '',
                     item.get('fee_tier_json') or ''))
            db._invalidate_choices_cache()
        return (True, '使用习惯导入成功')
    except Exception as e:
        return (False, f'使用习惯导入失败，已回滚：{e}')
