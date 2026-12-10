# -*- coding: utf-8 -*-
"""v1 -> v2 数据迁移脚本（审计 P0-1 整改第4条）。

规则：
- 只读旧库 data/policies.db，写入新库 data/policies_v2.db（由 --target 指定，默认）；
- 不删除、不修改旧库任何记录；不覆盖原始正文/快照；
- 67条TEST MODE included 撤回为 classification_pending + review_pending：
  * processing_status: included -> classification_pending（正文已抓取，等真实LLM）
  * classification_mode='rule_test', classification_status='pending', review_status='pending'
  * 清空 primary_domain/relevance 正式值（保留 classification_json 原始测试输出作为历史审计）
  * policy_domains / policy_tags 全部删除（测试产物不作为正式关联）
- 17条excluded（同为TEST MODE）：撤回为 classification_pending（重判，避免误杀）
- 2条error：转为 extract_failed_retryable，可重试；
- excluded的discovered_items保留（初筛排除与分类无关，不受影响）；
- discovered_items.process_state 回填；
- raw_files 保留（历史快照），但提取质量需在重抓时以v2标准重建。

用法: python scripts/migrate_v1_to_v2.py [--source data/policies.db] [--target data/policies_v2.db]
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.database import init_db, now_iso


def migrate(source_path: str, target_path: str, dry_run: bool = False):
    src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    tgt = init_db(target_path) if not dry_run else None

    # 主数据先由Pipeline同步——这里仅做最小同步（regions/departments/sources由CLI运行时同步）
    if tgt:
        from src.pipeline import Pipeline
        Pipeline(db_path=target_path).conn.close()
        tgt = sqlite3.connect(target_path)
        tgt.row_factory = sqlite3.Row
        tgt.execute("PRAGMA foreign_keys=ON")

    stats = {"policies": 0, "included_downgraded": 0, "excluded_downgraded": 0,
             "error_to_retry": 0, "discovered": 0, "raw_files": 0,
             "policy_sources": 0, "batches": 0, "logs": 0}
    if dry_run:
        rows = src.execute("SELECT policy_id, processing_status FROM policies").fetchall()
        for r in rows:
            stats["policies"] += 1
            if r["processing_status"] == "included":
                stats["included_downgraded"] += 1
            elif r["processing_status"] == "excluded":
                stats["excluded_downgraded"] += 1
            elif r["processing_status"] == "error":
                stats["error_to_retry"] += 1
        print("[dry-run] 迁移计划:", stats)
        return stats

    # policies：逐条映射（batch FK问题已修：discovered_items.batch_id置NULL）
    cols = [r[1] for r in src.execute("PRAGMA table_info(policies)")]
    for row in src.execute("SELECT * FROM policies"):
        d = dict(row)
        pid = d["policy_id"]
        old_status = d["processing_status"]
        was_json = d.get("classification_json") or ""
        was_test = "TEST MODE" in (d.get("summary") or "") or "rule_test" in was_json
        if old_status == "included":
            new_status = "classification_pending"
            stats["included_downgraded"] += 1
            relevance, pd = None, None
        elif old_status == "excluded":
            new_status = "classification_pending"
            stats["excluded_downgraded"] += 1
            relevance, pd = None, None
        elif old_status == "error":
            new_status = "extract_failed_retryable"
            stats["error_to_retry"] += 1
            relevance, pd = None, None
        else:
            new_status = "fetch_pending"
            relevance, pd = None, None
        tgt.execute(
            """INSERT INTO policies(policy_id, title, document_number, region_id,
               administrative_level, published_at, primary_domain, relevance, summary,
               full_text, canonical_url, content_hash, title_norm, classification_reason,
               classification_json, needs_review, processing_status,
               first_seen_at, last_checked_at, created_at, updated_at,
               classification_mode, classification_status, review_status,
               classification_version, issuer_names, attempt_count, fetch_attempts,
               last_attempt_at, next_retry_at, last_error)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, d["title"], d["document_number"], d["region_id"],
             d["administrative_level"], d["published_at"], pd, relevance, None,
             d["full_text"], d["canonical_url"], d["content_hash"], d["title_norm"],
             None,
             json.dumps({"v1_test_mode_archive": json.loads(was_json)} if was_json else {},
                        ensure_ascii=False)[:15000],
             1, new_status, d["first_seen_at"], d["last_checked_at"], d["created_at"],
             now_iso(), "rule_test" if was_test else None, "pending", "pending",
             "migrated_from_v1", d.get("issuer_names") or None,
             1 if old_status == "error" else 0,
             1 if d["full_text"] else 0,
             now_iso() if old_status == "error" else None,
             None, d.get("classification_reason") if old_status == "error" else None))
        stats["policies"] += 1

    # 测试模式产物关联（policy_domains/policy_tags）不迁移：正式关联待真实分类后生成
    # discovered_items：保留全部（含excluded筛选日志）。batch_id指向v1批次，置NULL避免FK断裂
    for row in src.execute("SELECT * FROM discovered_items"):
        d = dict(row)
        tgt.execute(
            """INSERT OR IGNORE INTO discovered_items(item_id, source_id, batch_id, title,
               url, published_at, screen_result, screen_reason, policy_id, discovered_at,
               process_state)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (d["item_id"], _map_source(tgt, src, d["source_id"]), None,
             d["title"], d["url"], d["published_at"], d["screen_result"],
             d["screen_reason"], d["policy_id"], d["discovered_at"],
             "done" if d["screen_result"] == "excluded" else "processing"))
        stats["discovered"] += 1

    # raw_files：保留快照元数据（历史审计）
    for row in src.execute("SELECT * FROM raw_files"):
        d = dict(row)
        tgt.execute(
            """INSERT INTO raw_files(file_id, policy_id, url, file_type, file_path, sha256,
               extracted_ok, note, created_at, file_role, real_type, file_size, extractor,
               quality_score, fail_reason, attach_index)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (d["file_id"], d["policy_id"], d["url"], d["file_type"], d["file_path"],
             d["sha256"], d["extracted_ok"],
             (d.get("note") or "") + " [v1迁移:元数据不完整，重抓时按v2标准重建]",
             d["created_at"], "main", d["file_type"], None, "v1_legacy", None, None, 0))
        stats["raw_files"] += 1

    # policy_sources：来源ID需要映射
    for row in src.execute("SELECT * FROM policy_sources"):
        d = dict(row)
        tgt.execute(
            """INSERT OR IGNORE INTO policy_sources(policy_id, source_id, discovered_url,
               discovered_at, is_canonical) VALUES(?,?,?,?,?)""",
            (d["policy_id"], _map_source(tgt, src, d["source_id"]), d["discovered_url"],
             d["discovered_at"], d["is_canonical"]))
        stats["policy_sources"] += 1

    tgt.commit()
    print("迁移完成:", stats)
    print(f"旧库未修改: {source_path}")
    return stats


def _map_source(tgt, src, old_sid: int) -> int:
    row = src.execute("SELECT source_url FROM sources WHERE source_id=?", (old_sid,)).fetchone()
    if not row:
        return old_sid
    new = tgt.execute("SELECT source_id FROM sources WHERE source_url=?",
                      (row["source_url"],)).fetchone()
    return new[0] if new else old_sid


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="data/policies.db")
    ap.add_argument("--target", default="data/policies_v2.db")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not Path(args.source).exists():
        sys.exit(f"源库不存在: {args.source}")
    migrate(args.source, args.target, args.dry_run)
