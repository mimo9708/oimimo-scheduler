# -*- coding: utf-8 -*-
"""oimimo scheduler — 纯逻辑服务层（Spec 45 / A03-1，决策变更申请 D26）。

本目录放置从 app/db 抽取的**纯逻辑服务**（无路由、无 SQL 连接管理）：
- `finance.py`：订单金额公式唯一事实源（Spec 45）。

依赖方向约束（D26）：`app → db → services`、`app → services`（经 db 已 init）；
`services/` 内**禁止 import app**；对 db 的依赖仅允许 init 注册形态（见 finance.py）。
后续 Spec 46/47/48 的 payment / archive / stats / adjustment 服务沿用同一模式。
"""
