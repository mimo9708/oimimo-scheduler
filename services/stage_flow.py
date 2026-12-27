# -*- coding: utf-8 -*-
"""阶段流程统一解析入口（Spec 62 / D14）：列表、详情、编辑、看板、日历、模板预览共用。

本模块为**纯逻辑**：不 import db、不碰 settings 表；只读依赖由 db.py import 时经
`init()` 注册（服务定位器模式，D26 依赖单向 db → services）。

身份模型（D2）：阶段业务身份为 `(flow_id, stage_id)`；显示名不是键。
- 跨流程允许同名阶段、同名流程；身份靠 id 区分。
- 同一流程内禁止同名显示名（validate_flow_v2 拒绝）。
- 阶段改名只改 label、id 不变（rename_stage）。

数据形状：
- v2 流程：{'version':2,'id','name','enabled','stages':[{'id','label','kind','progress','locked'}]}
- v2 订单快照：{'version':2,'flow_id','stages':[{'id','progress'}]}
- v1 数组（旧库）由 db 层适配函数归一为上述形状后传入；本模块只认统一形状。
"""

from __future__ import annotations

# 依赖注册表：db import 时由 stage_flow.init(...) 填充。
_DEPS: dict = {}


def init(*, default_flows_fn, stage_label_fn, normalize_stage_fn,
         first_stage_id, last_stage_id, refund_stage_id) -> None:
    """注册只读依赖（db.py import 时调用一次；重复调用幂等）。

    default_flows_fn: 零参 callable -> v2 形状的默认流程列表（出厂默认，非用户预设）。
    stage_label_fn: callable(stage_id) -> 中文显示名（系统 code + 自定义 stg_）。
    normalize_stage_fn: callable(raw) -> 阶段 code（中文旧值归一）。
    first_stage_id/last_stage_id/refund_stage_id: 锁定锚点与独立退终态 id。
    """
    _DEPS.update(
        default_flows_fn=default_flows_fn,
        stage_label_fn=stage_label_fn,
        normalize_stage_fn=normalize_stage_fn,
        first_stage_id=first_stage_id,
        last_stage_id=last_stage_id,
        refund_stage_id=refund_stage_id,
    )


def _dep(name):
    if not _DEPS:
        raise RuntimeError('services.stage_flow 未初始化：须经 db import 注册依赖')
    return _DEPS[name]


def _label(stage_id: str, explicit: str | None = None) -> str:
    """显示名优先用流程定义自带的 label；否则经注册的 label_fn 解析。"""
    if explicit:
        return explicit
    try:
        return _dep('stage_label_fn')(stage_id) or stage_id
    except Exception:
        return stage_id


def _normalize(stage_id):
    try:
        return _dep('normalize_stage_fn')(stage_id)
    except Exception:
        return stage_id


# ── 结构校验与改名 ────────────────────────────────────────────────────────

def validate_flow_v2(flow: dict) -> tuple[bool, str]:
    """校验一条 v2 流程：首尾锚点、kind、进度递增、同流程显示名唯一。

    流程名称允许重复（D6，不校验 name 唯一）；跨流程同名阶段允许（D3）。
    """
    stages = flow.get('stages') or []
    if not isinstance(stages, list) or len(stages) < 2:
        return False, '至少需要 2 个阶段（首尾锚点）'
    first_id = _dep('first_stage_id')
    last_id = _dep('last_stage_id')
    if _normalize(stages[0].get('id')) != first_id:
        return False, f'首阶段必须为 {first_id}'
    if _normalize(stages[-1].get('id')) != last_id:
        return False, f'末阶段必须为 {last_id}'
    if int(stages[0].get('progress', -1)) != 0:
        return False, '首阶段进度必须为 0%'
    if int(stages[-1].get('progress', -1)) != 100:
        return False, '末阶段进度必须为 100%'
    seen_labels: set[str] = set()
    prev = 0
    for i, s in enumerate(stages):
        if not isinstance(s, dict) or not s.get('id'):
            return False, f'第 {i + 1} 项结构非法'
        label = (s.get('label') or _label(s['id'])).strip()
        if not label:
            return False, f'第 {i + 1} 项显示名为空'
        if label in seen_labels:
            return False, f'阶段显示名「{label}」重复'
        seen_labels.add(label)
        progress = int(s.get('progress', -1))
        if i != 0 and i != len(stages) - 1:
            if s.get('kind') == 'done' or _normalize(s['id']) in (
                    _dep('refund_stage_id'), last_id):
                return False, f'终态阶段不能作为中间阶段'
            if not (prev < progress < 100):
                return False, f'第 {i + 1} 项进度必须严格递增且在 0-100 之间'
        prev = progress
    return True, ''


def rename_stage(flow: dict, stage_id: str, new_label: str) -> dict:
    """改名只改 label、保留 id（D5）。返回新 dict，不改入参。"""
    out = dict(flow, stages=[dict(s) for s in flow.get('stages', [])])
    for s in out['stages']:
        if s.get('id') == stage_id:
            s['label'] = new_label
    return out


# ── 统一解析入口 ──────────────────────────────────────────────────────────

def resolve_order_stage_flow(order, *, flows=None, flow_id=None) -> dict:
    """解析订单的阶段流程上下文（只读，不改订单）。

    flows: v2 形状的流程列表；未传时经 default_flows_fn 取（由 db 注入用户预设或默认）。
    flow_id: 显式指定订单所属流程；不传时从订单 v2 快照的 flow_id 取。
    无快照/未知 flow 时回退出厂默认流程（非用户第一条预设）。

    返回 dict：flow_id / flow_name / stages / current_stage_id / current_label /
    current_index / previous_stage / next_stage / lifecycle / is_valid / warnings。
    """
    warnings: list[str] = []
    all_flows = flows if flows is not None else _dep('default_flows_fn')()

    # 订单快照（v2 归一形状）
    snap = _snapshot_from_order(order)
    snap_flow_id = flow_id or (snap.get('flow_id') if isinstance(snap, dict) else None)
    snap_stages = snap.get('stages') if isinstance(snap, dict) else snap

    # 选流程：按 flow_id 精确匹配；否则回退出厂默认（不取用户第一条预设）。
    # 关键：回退源恒为 default_flows_fn（出厂默认），而非调用方传入的 flows——
    # 后者通常是用户预设，取它会让历史订单随用户改动漂移（卡 261 已确认的缺陷）。
    chosen = None
    if snap_flow_id:
        chosen = next((f for f in all_flows if f.get('id') == snap_flow_id), None)
    if chosen is None:
        defaults = _dep('default_flows_fn')()
        chosen = defaults[0] if defaults else None
        warnings.append('未匹配到订单流程快照，回退出厂默认流程')

    flow_stages = [_norm_stage(s) for s in (chosen.get('stages', []) if chosen else [])]
    # 若订单快照自带阶段序列且与流程定义不同（历史快照），优先用快照保真显示路径
    eff_stages = [_norm_stage(s) for s in snap_stages] if snap_stages else flow_stages
    stage_ids = [s['id'] for s in eff_stages]

    cur_raw = None
    if order is not None:
        try:
            cur_raw = order['current_stage'] if isinstance(order, dict) else getattr(order, 'current_stage', None)
        except Exception:
            cur_raw = None
    cur = _normalize(cur_raw) if cur_raw else None

    cur_idx = stage_ids.index(cur) if cur in stage_ids else -1
    is_valid = cur_idx >= 0
    if not is_valid and cur:
        warnings.append(f'当前阶段「{cur}」不在本单流程内，需核对')

    # 显示名映射：快照可能只存 id/progress（v2 快照不含 label），此时从流程定义补 label。
    label_map = {}
    for s in flow_stages:
        if isinstance(s, dict) and s.get('id') and s.get('label'):
            label_map[s['id']] = s['label']
    for s in eff_stages:
        if isinstance(s, dict) and s.get('id') and s.get('label'):
            label_map[s['id']] = s['label']  # 快照自带 label 时优先
    current_label = _label(cur, label_map.get(cur)) if cur else ''

    # 上一/下一阶段：退单不进序列；越界时无 prev/next
    previous = stage_ids[cur_idx - 1] if cur_idx > 0 else None
    nxt = stage_ids[cur_idx + 1] if 0 <= cur_idx < len(stage_ids) - 1 else None

    lifecycle = _lifecycle(cur, stage_ids)

    return {
        'flow_id': chosen.get('id') if chosen else None,
        'flow_name': chosen.get('name') if chosen else '',
        'stages': list(eff_stages),
        'current_stage_id': cur,
        'current_label': current_label,
        'current_index': cur_idx,
        'previous_stage': previous,
        'next_stage': nxt,
        'lifecycle': lifecycle,
        'is_valid': is_valid,
        'warnings': warnings,
    }


def _norm_stage(s) -> dict:
    """把任意阶段项归一为 {'id','label','progress','kind'}。

    兼容 v1（name 键 + 中文旧值）/ v2（id 键）/ 流程定义（带 label/kind）。
    """
    # 注意：label 缺省留空而非 _label(sid)——快照项通常只存 id/progress，
    # 真显示名应由流程定义（flow_stages）提供；此处填假 label 会覆盖流程定义。
    if isinstance(s, str):
        sid = _normalize(s)
        return {'id': sid, 'raw_id': s, 'label': '', 'progress': 0, 'kind': 'work'}
    if not isinstance(s, dict):
        return {'id': '', 'raw_id': '', 'label': '', 'progress': 0, 'kind': 'work'}
    raw_id = s.get('id') if s.get('id') is not None else s.get('name')
    sid = _normalize(raw_id) if raw_id else ''
    return {
        'id': sid,
        'raw_id': raw_id,  # 原始值（v1 中文名保真）：旧消费者 get_order_stage_flow 逐字输出
        'label': s.get('label') or '',
        'progress': int(s.get('progress', 0) or 0),
        'kind': s.get('kind', 'work'),
    }


def _snapshot_from_order(order) -> dict | list:
    """从订单取 stage_flow 原始值并归一为 v2 快照形状（兼容 v1 数组 / v2 对象）。"""
    raw = None
    if order is not None:
        try:
            raw = order['stage_flow'] if isinstance(order, dict) else getattr(order, 'stage_flow', None)
        except Exception:
            raw = None
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        return {'flow_id': None, 'stages': raw}
    if isinstance(raw, str):
        # 容错：直接传 JSON 字符串的情况（db 层通常已解析）
        try:
            import json
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
            if isinstance(data, list):
                return {'flow_id': None, 'stages': data}
        except Exception:
            pass
    return {}


def _lifecycle(current, stage_ids) -> str:
    """生命周期大类：退单 / 完成 / 进行中 / 待开始。终态判定用锁定 id。"""
    if not current:
        return 'todo'
    if current == _dep('refund_stage_id'):
        return 'refund'
    if current == _dep('last_stage_id'):
        return 'done'
    if current == _dep('first_stage_id') or (stage_ids and current == stage_ids[0]):
        return 'todo'
    return 'in_progress'
