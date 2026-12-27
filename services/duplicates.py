# -*- coding: utf-8 -*-
"""重复判定纯模块（Spec 68 卡 289）。

本模块为**纯逻辑**：不 import db、不 import models、不 import app、零 I/O。
调用方喂「候选记录」与「既有记录索引」，本模块只做判定，返回结构化结果。

统一三条判据（与既有 CSV 导入 `_detect_import_duplicates` 一致，供 CSV 导入与
米画师导入共用，单一真源）：
① 平台链接全同
② 客户名 + 项目名 + 创建日期 全同
③ 文件内重复（前行同 ②）

米画师场景在 ② 基础上扩展判据（客户 + 项目名相同且既有订单未结束），由调用方
传入 `mode` 与既有记录索引的形态决定，见 `judge_duplicate` 参数说明。
"""

from __future__ import annotations

from typing import Callable


def judge_duplicate(
    candidates: list[dict],
    existing: list[dict],
    *,
    existing_url_index: dict[str, dict] | None = None,
    existing_name_index: dict[tuple, dict] | None = None,
) -> list[dict]:
    """给定候选记录与既有记录，逐条返回重复判定结果。

    Args:
        candidates: 候选记录列表，每条为字段 dict（至少含 platform_url / customer_name /
            project_name / created_at / n）。
        existing: 既有订单记录列表（通常为全量含归档）。
        existing_url_index / existing_name_index: 可选，若调用方已建好索引则复用；
            否则本函数内部构建（纯内存，不写库）。

    Returns:
        与 candidates 等长的 list[dict]，每条：
        ``{'is_dup': bool, 'criterion': str, 'matched_id': int|None, 'reason': str}``
        criterion ∈ {'url', 'name', 'intra', ''}。

    判据沿用 CSV 导入既有语义：
    - url：platform_url 全同（匹配 order['id']）
    - name：客户名 + 项目名 + 创建日期 全同
    - intra：文件内前行重复（同 name 键）

    注意：本函数保持与 `app._detect_import_duplicates` **逐位一致**，仅做纯化抽取；
    米画师的「未结束」扩展判据由调用方在传入 existing 前自行过滤（本模块不臆断业务）。
    """
    by_url = dict(existing_url_index or {})
    by_name = dict(existing_name_index or {})
    if existing_url_index is None or existing_name_index is None:
        for o in existing:
            url = (o.get('platform_url') or '').strip()
            if url:
                by_url.setdefault(url, o)
            cname = (o.get('customer_name') or '').strip()
            pname = (o.get('project_name') or '').strip()
            cdate = (o.get('created_at') or '')[:10]
            if cname and pname and cdate:
                by_name.setdefault((cname, pname, cdate), o)

    out: list[dict] = []
    seen_name: dict[tuple, int] = {}
    for item in candidates:
        n = item.get('n')
        data = item.get('data') or item
        dup = {'is_dup': False, 'criterion': '', 'matched_id': None, 'reason': ''}
        url = (data.get('platform_url') or '').strip()
        cname = (data.get('customer_name') or '').strip()
        pname = (data.get('project_name') or '').strip()
        cdate = (data.get('created_at') or '')[:10]
        if url and url in by_url:
            hit = by_url[url]
            dup = {'is_dup': True, 'criterion': 'url', 'matched_id': hit.get('id'),
                   'reason': f'平台链接与订单 #{hit.get("id")} 完全相同'}
        else:
            key = (cname, pname, cdate)
            if cname and pname and cdate and key in by_name:
                hit = by_name[key]
                dup = {'is_dup': True, 'criterion': 'name', 'matched_id': hit.get('id'),
                       'reason': f'客户+项目名+创建日期与订单 #{hit.get("id")} 完全相同'}
            elif cname and pname and cdate and key in seen_name:
                dup = {'is_dup': True, 'criterion': 'intra', 'matched_id': None,
                       'reason': f'与文件内第 {seen_name[key]} 行重复'}
            elif cname and pname and cdate:
                seen_name[key] = n
        out.append(dup)
    return out
