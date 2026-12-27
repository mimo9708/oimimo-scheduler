# -*- coding: utf-8 -*-
"""智能填写解析服务（Spec 92）。

本模块为**纯逻辑**：不 import db、不 import app、不 import models、零 I/O、零网络。
- 本地规则解析 `parse_local`：内置正则/归一，离线可用、可解释。
- 云端结果规整 `normalize_cloud_result`：把云端返回的 JSON 规整为与 `parse_local`
  一致的统一结构（不含网络请求——网络层由 app 路由负责）。

统一结果结构（前端「预览勾选 → 填入」共用）：
    {
        "results": [
            # {"field": <表单字段名>, "value": <值>, "conf": "sure"|"guess"},
            ...
        ],
        "unrecognized": ["没读懂的原文字符串", ...],
    }

字段白名单（Spec 92 §4）：customer / project_name / source / commission_type /
is_commercial / deposit / balance / payment_mode / page_deadline / scheduled_start /
scheduled_end / platform_fee_pct / notes。**明确不解析**：payment_status、收款约定、
收款流水、stage_flow、estimated_hours。
"""
from __future__ import annotations

import re
from typing import Any

# ── 金额归一 ──────────────────────────────────────────────

# 中文大写数字 → 数值（常见金额写法）
_CN_NUM = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6,
           '七': 7, '八': 8, '九': 9}
_CN_UNIT = {'十': 10, '百': 100, '千': 1000}


def _cn_to_int(s: str) -> int | None:
    """简单中文整数 → int；支持「一千二」（=1200）这类末尾省单位的常见口语。

    末位若为无单位数字且前面出现过「十/百/千」，按「前一单位 ÷ 10」计（口语省略）。
    不支持「万」以上与单位换算的其他情况返回 None。
    """
    if not s or not all(ch in _CN_NUM or ch in _CN_UNIT for ch in s):
        return None
    total, cur = 0, 0
    last_unit = 1
    for ch in s:
        if ch in _CN_NUM:
            cur = _CN_NUM[ch]
        elif ch in _CN_UNIT:
            u = _CN_UNIT[ch]
            if cur:
                total += cur * u
            else:
                total += u
            cur = 0
            last_unit = u
    # 末尾无单位数字：口语省略（「一千二」= 1000 + 2×(1000/10)=1200）
    if cur:
        total += cur * (last_unit // 10 or 1)
    return total


def parse_amount(raw: str) -> float | None:
    """把常见金额写法归一为 float。失败返回 None。

    支持：`1200` / `1,200` / `￥1200` / `¥1200` / `1200元` / `1200蚊` /
    `一千二` / `1200.5`。不支持负号与「万」以上单位。
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # 中文整数
    if re.fullmatch(r'[零一二两三四五六七八九十百千]+', s):
        v = _cn_to_int(s)
        return float(v) if v is not None else None
    # 阿拉伯数字：去货币符号/千分位/单位
    m = re.search(r'\d+(?:\.\d+)?', s.replace(',', ''))
    if not m:
        return None
    try:
        return round(float(m.group(0)), 2)
    except ValueError:
        return None


def parse_percent(raw: str) -> float | None:
    """百分比归一（`5` / `5%` / `5.5%` / `抽成5%` 中的数字）→ float。"""
    if raw is None:
        return None
    m = re.search(r'(\d+(?:\.\d+)?)\s*%?', str(raw))
    if not m:
        return None
    try:
        return round(float(m.group(1)), 2)
    except ValueError:
        return None


def parse_date(raw: str, year: int) -> str | None:
    """`X月Y日` / `X月Y号` / `X月Y` 补当年 → `YYYY-MM-DD`；已是 ISO 则原样（年份滞后则用当年）。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', s):
        # 模型常把「4月5日」误锚成过去年份（如去年）；排期场景不会跨到去年，补为当年
        iso_year = int(s[:4])
        if iso_year < year:
            return f'{year}-{s[5:]}'
        return s
    m = re.search(r'(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?', s)
    if not m:
        return None
    mm, dd = int(m.group(1)), int(m.group(2))
    if not (1 <= mm <= 12 and 1 <= dd <= 31):
        return None
    return f'{year}-{mm:02d}-{dd:02d}'


# ── 本地规则 ──────────────────────────────────────────────

# 每条规则： (字段名, [候选正则...], 归一函数, 置信度)
# 命中第一个非空提取即止。归一函数返回 None 表示该次命中无效，继续尝试下一条。
# 调用方在文件底部按需 import datetime 以获得当年。
# 每字段金额捕获：货币符号/中文单位可选，数字(可小数)，可带 元/蚊/块；且其后不能紧跟日期字（月/日/号/点），
# 避免把「尾款4月20日」里的「4」误当金额。
_AMOUNT = r'(?:[￥¥]?\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*[元蚊块]?|[\u4e00-\u9fa5零一二两三四五六七八九十百千]+)'


def _field_rules(year: int) -> list[tuple[str, list[str], Any, str]]:
    def _d(x): return parse_date(x, year)
    return [
        ('customer', [r'客户\s*[:：]?\s*([^\s，,（(约要画做接]+)'],
         lambda v: v.strip() if v and v.strip() else None, 'sure'),
        ('project_name', [r'约了\s*[:：]?\s*(?:一张|一个|一单)?\s*([^，,。\n]+)',
                          r'(?:画|约|做)\s*[:：]?\s*(?:一张|一个)?\s*([^，,。\n]+)'],
         lambda v: v.strip() if v and v.strip() else None, 'sure'),
        ('source', [r'(?:来自|在|从)\s*(米画师|B站工坊|B站|画加|微信|QQ|微博|半次元|贴吧)\s*(?:约|接|下)'],
         lambda v: v.strip() if v else None, 'sure'),
        ('commission_type', [r'(?:要|画|约)\s*[:：]?\s*(半身|全身|大头|色稿|立绘|Q版|场景插画|人物|头像|服设|双人|插图|插画)'],
         lambda v: v.strip() if v else None, 'guess'),
        ('deposit', [r'定金\s*[:：]?\s*(' + _AMOUNT + r')(?!\s*[月日号点])'],
         lambda v: parse_amount(v), 'sure'),
        ('balance', [r'尾款\s*[:：]?\s*(' + _AMOUNT + r')(?!\s*[月日号点])'],
         lambda v: parse_amount(v), 'sure'),
        ('page_deadline', [r'(\d{1,2}\s*月\s*\d{1,2}\s*[日号]?(?:前|之前)?)\s*(?:交稿|交图|交单|交付|截稿|截止|完结|完工|完成|结清|给稿|成品)',
                           r'(?:交稿|交图|交单|交付|截稿|截止|完成|结清)\s*[:：]?\s*(\d{1,2}\s*月\s*\d{1,2}\s*[日号]?)'],
         _d, 'sure'),
        ('scheduled_start', [r'(\d{1,2}\s*月\s*\d{1,2}\s*[日号]?)\s*(?:开始|开工|起稿|动笔|开始画|交草稿|草稿|线稿)',
                             r'(?:开始|开工|起稿|草稿)\s*[:：]?\s*(\d{1,2}\s*月\s*\d{1,2}\s*[日号]?)'],
         _d, 'sure'),
        ('scheduled_end', [r'(\d{1,2}\s*月\s*\d{1,2}\s*[日号]?)\s*(?:结束|收尾|完结|完工|完成|交稿|交图|交单|交付|交成图|成图|结清)'],
         _d, 'sure'),
        ('platform_fee_pct', [r'(?:抽成|抽|手续费|平台费|平台抽)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*%?'],
         lambda v: parse_percent(v), 'sure'),
        ('notes', [r'备注\s*[:：]\s*(.+?)(?:\n|$)'],
         lambda v: v.strip() if v and v.strip() else None, 'sure'),
    ]


def _extract_balance_from_price(text: str) -> tuple[float | None, str]:
    """由「价格 − 定金」推断尾款（guess 置信度）。返回 (尾款, 置信度)。"""
    def _grab(pat):
        m = re.search(pat, text)
        return parse_amount(m.group(1)) if m else None
    price = _grab(r'(?:价格|总价|稿费|一共)\s*[:：]?\s*(' + _AMOUNT + r')(?!\s*[月日号点])')
    dep = _grab(r'定金\s*[:：]?\s*(' + _AMOUNT + r')(?!\s*[月日号点])')
    if price is not None and dep is not None and price >= dep:
        return round(price - dep, 2), 'guess'
    return None, 'guess'


def parse_local(text: str, year: int | None = None) -> dict:
    """本地规则解析。返回 {"results": [...], "unrecognized": [...]}。"""
    results: list[dict] = []
    t = (text or '').strip()
    if not t:
        return {'results': [], 'unrecognized': []}
    if year is None:
        import datetime
        year = datetime.date.today().year

    seen: set[str] = set()
    for field, pats, norm, conf in _field_rules(year):
        # 跳过已确定命中的字段（避免重复）——但定金/尾款允许二者并存不同字段，故按 field 去重即可
        if field in seen:
            continue
        for p in pats:
            m = re.search(p, t)
            if not m:
                continue
            val = m.group(1)
            out = norm(val) if norm else (val.strip() if val else None)
            if out is None or out == '':
                continue
            results.append({'field': field, 'value': out, 'conf': conf})
            seen.add(field)
            break

    # 尾款兜底：没有直接命中「尾款」时，由 价格−定金 推断（guess）
    if 'balance' not in seen:
        bal, conf = _extract_balance_from_price(t)
        if bal is not None:
            results.append({'field': 'balance', 'value': bal, 'conf': conf})
            seen.add('balance')

    # 收款方式：有定金+尾款（或价格+定金）→ installment（guess）
    if 'payment_mode' not in seen and ('deposit' in seen or 'balance' in seen):
        results.append({'field': 'payment_mode', 'value': 'installment', 'conf': 'guess'})
        seen.add('payment_mode')

    # 商用授权
    if 'is_commercial' not in seen and re.search(r'商用|买断|商业授权|授权商用', t):
        results.append({'field': 'is_commercial', 'value': True, 'conf': 'sure'})
        seen.add('is_commercial')

    # 过滤误抓：项目名不应是「商用/私用/授权/买断」这类词（常被「需要商用」误命中）
    bad_pn = {'商用', '私用', '授权', '买断', '商用授权', '非商用'}
    results = [r for r in results if not (r['field'] == 'project_name' and r['value'] in bad_pn)]

    return {'results': results, 'unrecognized': _unrecognized(t, seen)}


def _unrecognized(text: str, seen: set[str]) -> list[str]:
    """粗略抽取「没被规则消费」的线索性原文段（不含已识别字段），供前端提示。

    这里只做低误报的启发式：把明显含关键线索但没认出的片段列出来。为可解释性，
    首版只返回「备注之外、未被备注规则命中的整句」，避免算法味过重。
    """
    # 若备注已被识别，剩余未识别通常是被规则略过的自由描述。这里保持克制：
    # 只提示「未识别到客户/金额/日期」这类缺失，不强行切原文。
    missing: list[str] = []
    if 'customer' not in seen:
        missing.append('客户')
    if 'project_name' not in seen:
        missing.append('项目名称')
    if 'deposit' not in seen and 'balance' not in seen:
        missing.append('金额（定金/尾款）')
    if 'page_deadline' not in seen and 'scheduled_end' not in seen:
        missing.append('日期')
    # 有自由描述（非结构化），提示已保留待手动补
    long_frag = re.search(r'备注\s*[:：]\s*(.+?)(?:\n|$)', text)
    remaining = long_frag.group(1).strip() if long_frag and long_frag.group(1).strip() else ''
    out = []
    if missing:
        out.append('未能识别：' + '、'.join(missing) + '，已保留原文待手动补')
    if remaining and remaining not in (r.get('value', '') for r in []):
        pass
    return out


# ── 云端结果规整 ──────────────────────────────────────────

FIELD_WHITELIST = {
    'customer', 'project_name', 'source', 'commission_type', 'is_commercial',
    'deposit', 'balance', 'payment_mode', 'page_deadline', 'scheduled_start',
    'scheduled_end', 'platform_fee_pct', 'notes',
}


def normalize_cloud_result(payload: Any, text: str, year: int | None = None) -> dict:
    """把云端返回的任意 JSON 规整为统一结构。

    只接受白名单字段；金额/日期/百分比走与本地规则相同的归一；非法项静默丢弃
    （不抛错，保证「云端最差 = 什么也没填」，不破坏表单）。返回 {"results": [...], "unrecognized": [...]}。
    """
    if year is None:
        import datetime
        year = datetime.date.today().year
    results: list[dict] = []
    if isinstance(payload, dict):
        items = payload.get('results') or payload.get('fields') or payload.get('data')
        if isinstance(items, dict):
            items = [{'field': k, 'value': v} for k, v in items.items()]
    else:
        items = None
    if not isinstance(items, list):
        return {'results': [], 'unrecognized': []}

    seen: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        # 兼容两种形态：①{"field":..., "value":...} ②扁平 KV {"customer": "小鹿", ...}
        # （模型自然输出多为 ②，必须两种都认，否则整条解析结果会被丢光）
        if 'field' in it or 'name' in it:
            field = str(it.get('field') or it.get('name') or '').strip()
            raw = it.get('value')
            pairs = [(field, raw)]
        else:
            pairs = [(k, v) for k, v in it.items() if k in FIELD_WHITELIST]
        for field, raw in pairs:
            if field not in FIELD_WHITELIST or field in seen:
                continue
            val = _normalize_one(field, raw, year)
            if val is None or val == '':
                continue
            conf = 'sure' if it.get('conf') in (None, 'sure', '确定') else 'guess'
            results.append({'field': field, 'value': val, 'conf': conf})
            seen.add(field)

    return {'results': results, 'unrecognized': []}


def _normalize_one(field: str, raw: Any, year: int) -> Any:
    """按字段类型归一单个值；非法返回 None。"""
    if field in ('deposit', 'balance'):
        return parse_amount(raw if isinstance(raw, str) else (raw if raw is not None else None))
    if field == 'platform_fee_pct':
        return parse_percent(str(raw)) if raw is not None else None
    if field in ('page_deadline', 'scheduled_start', 'scheduled_end'):
        return parse_date(str(raw), year) if raw is not None else None
    if field == 'is_commercial':
        if isinstance(raw, bool):
            return raw
        return True if str(raw).strip().lower() in ('1', 'true', 'yes', '是', '商用') else None
    if field == 'payment_mode':
        v = str(raw).strip() if raw is not None else ''
        return v if v in ('simple', 'installment', '整单', '分期') else None
    if field in ('customer', 'project_name', 'source', 'commission_type', 'notes'):
        return str(raw).strip() if raw is not None else None
    return None

    return {'results': results, 'unrecognized': []}
