# -*- coding: utf-8 -*-
"""隔离副本富化验收复核：evidence逐字/受控标签/主领域/结构完整性。"""
import json
import re
import sqlite3
import sys

sys.path.insert(0, '.')
from src.enrich import load_tags

DB = 'data/enrich_trial/policies_enrich_trial.db'
conn = sqlite3.connect('file:%s?mode=ro' % DB, uri=True)
conn.row_factory = sqlite3.Row
ct = load_tags()

rows = conn.execute(
    "SELECT policy_id, title, relevance, primary_domain, summary, "
    "classification_reason, classification_json, needs_review, full_text "
    "FROM policies WHERE enrichment_version='glm_simplified_enrichment_v1' "
    "AND classification_status='classified' ORDER BY policy_id").fetchall()

n_ev_fail, n_tag_fail, n_pd_fail, n_struct_fail = [], [], [], []
rel = {'A': 0, 'B': 0, 'C': 0}
for r in rows:
    rel[r['relevance']] = rel.get(r['relevance'], 0) + 1
    cj = json.loads(r['classification_json'])
    # 结构
    ok_struct = (isinstance(cj.get('is_policy'), bool)
                 and cj.get('relevance') in ('high', 'medium', 'low')
                 and cj.get('content_completeness') in ('complete', 'partial',
                                                        'incomplete')
                 and isinstance(cj.get('needs_review'), bool))
    if not ok_struct:
        n_struct_fail.append(r['policy_id'])
    # evidence逐字（对DB正文）
    norm = re.sub(r'\s+', '', r['full_text'] or '')
    for e in cj.get('evidence', []):
        if re.sub(r'\s+', '', e) not in norm:
            n_ev_fail.append((r['policy_id'], e[:30]))
    # 受控标签
    for t in cj.get('tags', []):
        if ct.normalize(t) != t:
            n_tag_fail.append((r['policy_id'], t))
    # 主领域：high/medium必须有；comprehensive合法
    if (r['relevance'] in ('A', 'B') and not r['primary_domain']):
        n_pd_fail.append(r['policy_id'])

print('成功富化条数:', len(rows))
print('相关性: high=%d medium=%d low=%d' % (rel.get('A', 0), rel.get('B', 0),
                                           rel.get('C', 0)))
print('evidence逐字失败:', n_ev_fail if n_ev_fail else '0（全部命中正文）')
print('非受控标签:', n_tag_fail if n_tag_fail else '0（全部受控）')
print('high/medium主领域缺失:', n_pd_fail if n_pd_fail else '0')
print('结构不合法:', n_struct_fail if n_struct_fail else '0')
print('needs_review=1:', sum(1 for r in rows if r['needs_review']))
print('有摘要:', sum(1 for r in rows if (r['summary'] or '').strip()))
print('有理由:', sum(1 for r in rows if (r['classification_reason'] or '').strip()))

# 费用与调用
tot = conn.execute(
    "SELECT COUNT(*) c, SUM(prompt_tokens) pt, SUM(completion_tokens) ct_, "
    "SUM(COALESCE(cost_estimated,0)) cost FROM classification_history "
    "WHERE prompt_version='glm_simplified_enrichment_v1' AND call_status="
    "'classified'").fetchone()
calls = conn.execute(
    "SELECT call_status, COUNT(*) FROM classification_history "
    "WHERE prompt_version='glm_simplified_enrichment_v1' GROUP BY 1").fetchall()
print()
print('真实调用(classified): %s次 token in/out=%s/%s 费用=%.4f CNY'
      % (tot['c'], tot['pt'], tot['ct_'], tot['cost']))
print('调用状态分布:', [(c['call_status'], c[1]) for c in calls])
