# -*- coding: utf-8 -*-
"""归档 / 逾期服务（Spec 46 / A03-3）：逾期判定唯一事实源。

本模块为**纯逻辑**：不 import db。is_overdue_ddl 依赖枚举归一（经 init 注入）；
calc_is_overdue_flag 为零依赖纯函数（字符串比较）。依赖单向 db → services。
"""
from __future__ import annotations

# 依赖注册表：db import 时由 archive.init(...) 填充。
_DEPS: dict = {}


def init(*, enum_code_or_raw) -> None:
    """注册只读依赖（db.py import 时调用一次；重复调用幂等）。"""
    _DEPS['enum_code_or_raw'] = enum_code_or_raw


def _dep(name: str):
    if not _DEPS:
        raise RuntimeError('services.archive 未初始化：须经 db import 注册依赖')
    return _DEPS[name]


def calc_is_overdue_flag(scheduled_end, completed_at: str) -> int:
    """逾期完成判定：有排期截止日且 completed_at 晚于该日 → 1。"""
    if not scheduled_end or not completed_at:
        return 0
    try:
        return 1 if completed_at[:10] > str(scheduled_end)[:10] else 0
    except (TypeError, IndexError):
        return 0


def is_overdue_ddl(value) -> bool:
    """是否逾期（对未迁移的 `🔴逾期` 与已迁移的 `overdue` 同为真）。"""
    return _dep('enum_code_or_raw')('ddl', value) == 'overdue'
