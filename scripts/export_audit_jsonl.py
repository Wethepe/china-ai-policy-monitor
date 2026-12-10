# -*- coding: utf-8 -*-
"""导出独立人工审核JSONL（供人工复核富化结果，保留空白审核字段）。"""
import json
import re
import sqlite3
import sys

sys.path.insert(0, '.')

DB = sys.argv[1] if len(sys.argv) > 1 else \
    'data/enrich_trial/policies_enrich_trial.db'
OUT = sys.argv[2] if len(sys.argv) > 2 else \
    'data/enrich_trial/enrichment_audit_sample.jsonl'

conn = sqlite3.connect('file:%s?mode=ro' % DB, uri=True)
conn.row_factory = sqlite3.Row
rows = conn.execute(
    """SELECT p.policy_id, p.title, p.relevance, p.primary_domain, p.summary,
       p.classification_reason, p.classification_json, p.issuer_names,
       r.region_name, p.canonical_url
       FROM policies p JOIN regions r USING(region_id)
       WHERE p.enrichment_version='glm_simplified_enrichment_v1'
       AND p.classification_status='classified' ORDER BY p.policy_id""").fetchall()

with open(OUT, 'w', encoding='utf-8') as f:
    for r in rows:
        cj = json.loads(r['classification_json'])
        try:
            issuers = json.loads(r['issuer_names'] or '[]')
        except Exception:
            issuers = []
        rec = {
            "policy_id": r["policy_id"],
            "title": r["title"],
            "region": r["region_name"],
            "url": r["canonical_url"],
            "system_relevance": {"A": "high", "B": "medium", "C": "low"}.get(
                r["relevance"], r["relevance"]),
            "system_primary_domain": r["primary_domain"],
            "system_domains": cj.get("domains", []),
            "system_summary": r["summary"],
            "system_reason": r["classification_reason"],
            "system_tags": cj.get("tags", []),
            "system_evidence": cj.get("evidence", []),
            "system_issuers": issuers,
            "needs_review": bool(cj.get("needs_review")),
            "content_completeness": cj.get("content_completeness"),
            # 人工审核字段（空白待填）
            "auditor_relevance": "",
            "auditor_domains": "",
            "auditor_tags": "",
            "auditor_issuer": "",
            "auditor_notes": "",
        }
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
print("已导出 %d 条 -> %s" % (len(rows), OUT))
