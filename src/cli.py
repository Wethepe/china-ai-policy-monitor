# -*- coding: utf-8 -*-
"""命令行工具 v2。

整改对应（审计 P0-1验收要求 / P1-8）：
- query 默认只返回"正式政策"（included且非rule_test）；--stage 可分别查询
  classification_pending（待分类）/ review_pending（待人工复核）等；
- --domain 查询 policy_domains 关联表（含辅助领域），不再只查 primary_domain；
- review 命令支持人工批准/驳回（human模式才能included）；
- run 支持 --no-fetch/--no-classify 预扫描，后续运行自动续跑（状态机保证）。

用法：
  python -m src.cli run [--sources KEY,KEY] [--no-fetch] [--no-classify] [--max-pages N]
  python -m src.cli stats
  python -m src.cli query [--region BJ] [--domain 02] [--relevance A] [--days 7]
                          [--limit 20] [--urls]
                          [--stage included|classification_pending|review_pending|...]
  python -m src.cli show POLICY_ID
  python -m src.cli reclassify [--ids 1,2] [--pending] [--limit 50]
  python -m src.cli review POLICY_ID approve|reject [--note "..."]
  python -m src.cli sources [--region BJ] [--all]
  python -m src.cli verify [--region XX] [--force] [--include-disabled]
  python -m src.cli schedule
"""
import argparse
from pathlib import Path
import json
import logging
import sqlite3
import sys

from src import settings
from src.database import init_db, now_iso

logger = logging.getLogger(__name__)


def _pipeline():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(settings.LOG_DIR / "pipeline.log",
                                                      encoding="utf-8")])
    settings.LOG_DIR.mkdir(exist_ok=True)
    from src.pipeline import Pipeline
    return Pipeline()


def cmd_run(args):
    p = _pipeline()
    ids = args.sources.split(",") if args.sources else None
    batch_id = p.run(source_ids=ids, max_pages=args.max_pages,
                     fetch=not args.no_fetch, classify=not args.no_classify,
                     trigger="manual")
    print(f"批次完成: batch_id={batch_id}")
    _print_batch(p, batch_id)


def _print_batch(p, batch_id):
    row = p.conn.execute("SELECT status FROM crawl_batches WHERE batch_id=?",
                         (batch_id,)).fetchone()
    print(f"批次状态: {row['status'] if row else '?'}")
    print(f"{'来源':<28}{'发现':>5}{'新增':>5}{'候选':>5}{'排除':>5}{'失败':>5}  异常")
    for r in p.conn.execute(
            """SELECT s.column_name, l.items_found, l.items_new, l.candidates,
               l.excluded, l.failed, l.failure_reason, l.anomaly
               FROM crawl_logs l LEFT JOIN sources s USING(source_id)
               WHERE l.batch_id=? ORDER BY l.log_id""", (batch_id,)):
        print(f"{(r['column_name'] or '?')[:26]:<28}{r['items_found'] or 0:>5}"
              f"{r['items_new'] or 0:>5}{r['candidates'] or 0:>5}"
              f"{r['excluded'] or 0:>5}{r['failed'] or 0:>5}"
              f"  {r['anomaly'] or r['failure_reason'] or ''}"[:50])


def cmd_stats(args):
    conn = init_db(str(settings.DB_PATH))
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
    print("=== 数据库统计（默认库 %s）===" % settings.DB_PATH)
    print(f"政策总数: {q('SELECT COUNT(*) FROM policies')}")
    for st in ("included", "excluded", "classification_pending", "review_pending",
               "fetch_pending", "extract_failed_retryable",
               "classification_failed_retryable", "dead_letter", "fetched"):
        c = q("SELECT COUNT(*) FROM policies WHERE processing_status=?", st)
        if c:
            print(f"  {st}: {c}")
    formal = q("SELECT COUNT(*) FROM policies WHERE processing_status='included' "
               "AND classification_mode='llm'")
    human = q("SELECT COUNT(*) FROM policies WHERE processing_status='included' "
              "AND classification_mode='human'")
    rule_test_inc = q("SELECT COUNT(*) FROM policies WHERE processing_status='included' "
                      "AND classification_mode='rule_test'")
    print(f"正式included构成: LLM={formal} 人工={human} rule_test(必须为0)={rule_test_inc}")
    print(f"已发现条目: {q('SELECT COUNT(*) FROM discovered_items')}")
    n_verified = q("SELECT COUNT(*) FROM sources WHERE verification_status='verified'")
    print(f"来源: {q('SELECT COUNT(*) FROM sources')} "
          f"(启用 {q('SELECT COUNT(*) FROM sources WHERE enabled=1')}, "
          f"verified {n_verified})")
    print("\n=== 正式收录按领域（含辅助领域，查关联表）===")
    for r in conn.execute(
            """SELECT pd.domain_id, p.relevance, COUNT(*) n FROM policy_domains pd
               JOIN policies p USING(policy_id)
               WHERE p.processing_status='included' GROUP BY pd.domain_id, p.relevance
               ORDER BY n DESC"""):
        print(f"  领域{r[0]} 相关性{r[1]}: {r[2]}")
    print("\n=== 各处理阶段（待办）===")
    for r in conn.execute(
            """SELECT processing_status, COUNT(*) n FROM policies
               WHERE processing_status NOT IN ('included','excluded') GROUP BY 1"""):
        print(f"  {r[0]}: {r[1]}")


def cmd_query(args):
    conn = init_db(str(settings.DB_PATH))
    where, params = ["1=1"], []
    stage = args.stage or "included"
    where.append("p.processing_status=?")
    params.append(stage)
    if args.region:
        where.append("p.region_id=?"); params.append(args.region)
    if args.domain:
        # P1-8整改：查关联表（含辅助领域）
        where.append("EXISTS (SELECT 1 FROM policy_domains pd WHERE pd.policy_id=p.policy_id "
                     "AND pd.domain_id=?)")
        params.append(args.domain)
    if args.relevance:
        where.append("p.relevance=?"); params.append(args.relevance)
    if args.days:
        where.append("p.first_seen_at >= datetime('now', ?)")
        params.append(f"-{args.days} days")
    rows = conn.execute(
        "SELECT p.policy_id, p.title, p.region_id, p.published_at, p.primary_domain, "
        "p.relevance, p.processing_status, p.classification_mode, p.canonical_url "
        "FROM policies p WHERE " + " AND ".join(where) +
        " ORDER BY p.published_at DESC LIMIT ?",
        [*params, args.limit]).fetchall()
    print(f"[stage={stage}] 匹配 {len(rows)} 条")
    for r in rows:
        print(f"#{r['policy_id']} [{r['region_id']}|{r['primary_domain'] or '-'}|"
              f"{r['relevance'] or '-'}|{r['classification_mode'] or '-'}] "
              f"{(r['published_at'] or '')[:10]} {r['title'][:52]}")
        if args.urls:
            print(f"    {r['canonical_url']}")


def cmd_show(args):
    conn = init_db(str(settings.DB_PATH))
    r = conn.execute("SELECT * FROM policies WHERE policy_id=?", (args.policy_id,)).fetchone()
    if not r:
        print("不存在"); return
    for k in r.keys():
        v = r[k]
        if k == "full_text" and v:
            v = f"({len(v)}字) " + v[:200] + "..."
        if k == "classification_json" and v:
            v = v[:300]
        print(f"{k:>24}: {v}")
    doms = conn.execute("SELECT domain_id, is_primary FROM policy_domains WHERE policy_id=?",
                        (args.policy_id,)).fetchall()
    tags = conn.execute("SELECT t.tag_name FROM policy_tags pt JOIN tags t USING(tag_id) "
                        "WHERE pt.policy_id=?", (args.policy_id,)).fetchall()
    srcs = conn.execute("SELECT s.source_key, ps.discovered_url, ps.is_canonical "
                        "FROM policy_sources ps JOIN sources s USING(source_id) "
                        "WHERE ps.policy_id=?", (args.policy_id,)).fetchall()
    hist = conn.execute("SELECT classification_mode, model, executed_at, validated, error "
                        "FROM classification_history WHERE policy_id=? "
                        "ORDER BY history_id", (args.policy_id,)).fetchall()
    files = conn.execute("SELECT file_role, real_type, sha256, extracted_ok, quality_score, "
                         "fail_reason FROM raw_files WHERE policy_id=?",
                         (args.policy_id,)).fetchall()
    print(f"{'domains':>24}: {[(d['domain_id'], '主' if d['is_primary'] else '辅') for d in doms]}")
    print(f"{'tags':>24}: {[t['tag_name'] for t in tags]}")
    print(f"{'sources':>24}:")
    for s in srcs:
        star = "★" if s['is_canonical'] else " "
        print(f"{'':>26}{star} {s['source_key']} {s['discovered_url'][:70]}")
    print(f"{'raw_files':>24}:")
    for f in files:
        print(f"{'':>26}{f['file_role']} {f['real_type']} ok={f['extracted_ok']} "
              f"q={f['quality_score']} {(f['fail_reason'] or '')[:40]}")
    print(f"{'classification_history':>24}:")
    for h in hist:
        print(f"{'':>26}{h['executed_at']} {h['classification_mode']}/{h['model'] or '-'} "
              f"validated={h['validated']} {(h['error'] or '')[:40]}")


def cmd_reclassify(args):
    p = _pipeline()
    if args.pending:
        rows = p.conn.execute(
            "SELECT policy_id, title, full_text FROM policies "
            "WHERE processing_status IN ('classification_pending',"
            "'classification_failed_retryable','review_pending') "
            "LIMIT ?", (args.limit or 50,)).fetchall()
    else:
        if not args.ids:
            print("请指定--ids 1,2或--pending"); return
        idlist = [int(x) for x in args.ids.split(",")]
        marks = ",".join("?" * len(idlist))
        rows = p.conn.execute(
            f"SELECT policy_id, title, full_text FROM policies "
            f"WHERE policy_id IN ({marks})", idlist).fetchall()
    n = 0
    for row in rows:
        p._classify_policy(row["policy_id"], row["title"], row["full_text"] or "")
        n += 1
    st = p.conn.execute("SELECT processing_status, COUNT(*) FROM policies "
                        "WHERE policy_id IN (%s) GROUP BY 1"
                        % ",".join(str(r["policy_id"]) for r in rows)).fetchall() if rows else []
    print(f"重分类提交 {n} 条; 状态分布: {[tuple(x) for x in st]}")


def cmd_review(args):
    """人工审核：approve/reject（内部映射approved/rejected）。
    批准要求完整分类字段，缺失项会列出（可--set key=value补充）。"""
    p = _pipeline()
    overrides = {}
    for kv in (args.set or []):
        k, _, v = kv.partition("=")
        if v.startswith("[") or v.startswith("{"):
            import json as _j
            try:
                v = _j.loads(v)
            except Exception:
                pass
        overrides[k] = v
    ok, missing = p.review(args.policy_id, args.decision, reviewer=args.reviewer,
                           note=args.note or "", overrides=overrides)
    if ok:
        r = p.conn.execute("SELECT processing_status, classification_mode, review_status "
                           "FROM policies WHERE policy_id=?", (args.policy_id,)).fetchone()
        print("policy#{0} {1}: 成功".format(args.policy_id, args.decision))
        print("  -> status={0} mode={1} review={2}".format(
            r["processing_status"], r["classification_mode"], r["review_status"]))
    else:
        print("policy#{0} {1}: 拒绝执行，缺失/不满足：".format(args.policy_id, args.decision))
        for m in missing:
            print("  - " + m)
        print('提示: 用 --set relevance=A --set primary_domain=02 '
              '--set domains=["02","03"] --set summary=... '
              '--set evidence=["原文句子"] --reviewer 姓名 --note 说明 补充后重试')


def cmd_sources(args):
    conn = init_db(str(settings.DB_PATH))
    where, params = "", []
    if args.region:
        where = "WHERE s.region_id=?"; params = [args.region]
    cond = ("AND" if where else "WHERE") + " s.enabled=1" if not args.all else ""
    rows = conn.execute(
        f"SELECT s.*, r.region_name FROM sources s JOIN regions r USING(region_id) "
        f"{where} {cond} ORDER BY s.source_id", params).fetchall()
    print(f"{'KEY':<16}{'地区':<8}{'栏目':<26}{'类型':<4}{'核验':<12}{'启用':<4}{'异常':<6}")
    for s in rows:
        print(f"{(s['source_key'] or str(s['source_id']))[:14]:<16}{s['region_name'][:6]:<8}"
              f"{s['column_name'][:24]:<26}{s['source_type']:<4}"
              f"{s['verification_status']:<12}{'是' if s['enabled'] else '否':<4}"
              f"{'!' if s['anomaly_note'] else '':<6}")
        if s['anomaly_note']:
            print(f"      异常: {s['anomaly_note'][:70]}")


def cmd_verify(args):
    import src.verify_sources as vs
    vs.main(args.region, force=args.force, include_disabled=args.include_disabled)


def cmd_push(args):
    """导出推送候选（第五轮四）：high/medium最近N天，JSON或Markdown。
    用法: python -m src.cli push [--days 1|7] [--level high|medium|all] [--format json|md] [--out FILE]
    """
    import json as _json
    import re as _re
    from src.database import init_db
    conn = init_db(str(settings.DB_PATH))
    lv_map = {"high": "A", "medium": "B"}
    if args.level == "all":
        lvls = ["A", "B"]
    else:
        lvls = [lv_map[args.level]]
    marks = ",".join("?" * len(lvls))
    rows = conn.execute(
        "SELECT p.policy_id, p.title, p.canonical_url, p.published_at, p.relevance, "
        "r.region_name, p.issuer_names, p.classification_json, p.needs_review, "
        "p.content_completeness, p.full_text "
        "FROM policies p JOIN regions r USING(region_id) "
        "WHERE p.relevance IN (" + marks + ") AND p.processing_status='included' "
        "AND p.first_seen_at >= datetime('now', ?) "
        "ORDER BY p.first_seen_at DESC",
        [*lvls, "-" + str(args.days) + " days"]).fetchall()
    out = []
    label_map = {"A": "high", "B": "medium", "C": "low"}
    for row in rows:
        cj = {}
        try:
            cj = _json.loads(row["classification_json"] or "{}")
        except Exception:
            pass
        norm = _re.sub(r"\s+", "", row["full_text"] or "")
        evs = [str(e) for e in (cj.get("evidence") or [])[:2]]
        try:
            issuers = _json.loads(row["issuer_names"] or "[]")
        except Exception:
            issuers = []
        out.append({
            "policy_id": row["policy_id"],
            "title": row["title"],
            "region": row["region_name"],
            "issuers": issuers,
            "published_at": row["published_at"],
            "relevance": label_map.get(row["relevance"], row["relevance"]),
            "reason": cj.get("reason") or "",
            "evidence": evs,
            "url": row["canonical_url"],
            "needs_review": bool(row["needs_review"]),
            "content_completeness": row["content_completeness"],
        })
    if args.format == "json":
        text = _json.dumps(out, ensure_ascii=False, indent=1)
    else:
        lines = ["# 推送候选（最近" + str(args.days) + "天，" + args.level + "）", ""]
        for x in out:
            flag = " ⚠️需人工核验" if x["needs_review"] else ""
            comp = "" if x["content_completeness"] == "complete" else " [正文" + str(x["content_completeness"]) + "]"
            lines.append("## [" + x["relevance"].upper() + "]" + flag + " " + x["title"])
            lines.append("- 地区: " + str(x["region"]) + " | 部门: " + ("、".join(x["issuers"]) or "-") +
                         " | 日期: " + str(x["published_at"] or "-") + comp)
            lines.append("- 理由: " + str(x["reason"]))
            for ev in x["evidence"]:
                lines.append('- 证据: "' + ev + '"')
            lines.append("- 原文: " + str(x["url"]))
            lines.append("")
        text = chr(10).join(lines)
    if args.out:
        from pathlib import Path as _P
        _P(args.out).write_text(text, encoding="utf-8")
        print("已导出 " + str(len(out)) + " 条 -> " + args.out)
    else:
        print(text)


def cmd_coverage(args):
    """第九轮：修正稳定覆盖统计。
    stable_scan=连续两批有返回（地区级）；stable_usable=源级(enabled+verified/trial+
    连续两批items_found>0且无失败+非news_only)。uncovered分四层；批次运行状态四类。
    """
    import json as _json
    import yaml as _yaml
    import sqlite3 as _sq
    from datetime import datetime as _dt
    from pathlib import Path as _P
    from src.database import init_db
    db_path = args.db or str(settings.DB_PATH)
    out_path = args.out or str(settings.DATA_DIR / "source_coverage_stats.json")
    ver_path = args.verification or str(settings.DATA_DIR / "source_verification.json")
    print("统计数据库: " + str(_P(db_path).resolve()))
    print("验证文件:   " + str(_P(ver_path).resolve()))
    print("输出文件:   " + str(_P(out_path).resolve()))
    vp = _P(ver_path)
    if not vp.exists():
        raise SystemExit("错误: 验证文件不存在: " + str(vp) +
                         "（不回退旧文件；请先verify或--verification指定）")
    sv_list = _json.loads(vp.read_text(encoding="utf-8"))
    sv = {r.get("source_key"): r for r in sv_list}
    print("验证时间:   " + str(max((r.get("verified_at") or "") for r in sv_list)))
    print("验证记录:   " + str(len(sv_list)) + " 条")
    if _P(db_path).exists():
        conn = _sq.connect("file:" + str(_P(db_path).resolve()) + "?mode=ro", uri=True)
    else:
        conn = init_db(db_path)
    conn.row_factory = _sq.Row
    cfg = _yaml.safe_load(open(settings.CONFIG_DIR / "policy_sources.yaml",
                               encoding="utf-8"))["sources"]
    if len(sv_list) != len(cfg):
        print("警告: 验证记录数(%d)与配置来源数(%d)不一致" % (len(sv_list), len(cfg)))
    regions = _yaml.safe_load(open(settings.CONFIG_DIR / "regions.yaml",
                                   encoding="utf-8"))["regions"]
    reg45 = {r["region_id"]: r["region_name"] for r in regions if r["region_id"] != "CN"}
    reg_ids = set(reg45)

    def name_list(ids):
        return [{"code": i, "name": reg45[i]} for i in sorted(ids)]

    if args.batch_id:
        batch_id = int(args.batch_id)
    else:
        row = conn.execute(
            "SELECT batch_id FROM crawl_batches ORDER BY batch_id DESC LIMIT 1").fetchone()
        batch_id = row["batch_id"] if row else None
    cur_ok, cur_zero, cur_new, cur_err = set(), set(), set(), set()
    hist_regions = set()
    if batch_id:
        for r in conn.execute(
                "SELECT s.region_id, s.source_key, l.items_found, l.items_new, "
                "l.failure_reason FROM crawl_logs l JOIN sources s USING(source_id) "
                "WHERE l.batch_id=?", (batch_id,)):
            rid = r["region_id"]
            if rid not in reg_ids:
                continue
            found = r["items_found"] or 0
            if (r["failure_reason"] or "") and found == 0:
                cur_err.add(rid)
            elif found > 0:
                cur_ok.add(rid)
                if (r["items_new"] or 0) > 0:
                    cur_new.add(rid)
            else:
                cur_zero.add(rid)
    for r in conn.execute(
            "SELECT DISTINCT s.region_id FROM sources s "
            "JOIN discovered_items d ON d.source_id = s.source_id"):
        if r["region_id"] in reg_ids:
            hist_regions.add(r["region_id"])

    enabled = {s["region_id"] for s in cfg
               if s["region_id"] in reg_ids and s.get("enabled", True)}
    registered = {s["region_id"] for s in cfg if s["region_id"] in reg_ids}
    ver_active, trial_active, experimental = set(), set(), set()
    key_to_dbid = {r["source_key"]: r["source_id"] for r in conn.execute(
        "SELECT source_id, source_key FROM sources")}
    src_usable = {}
    for s in cfg:
        rid = s["region_id"]
        if rid not in reg_ids or not s.get("enabled", True):
            continue
        v = sv.get(s.get("source_id"), {})
        status = v.get("status") or s.get("verification_status", "")
        role = v.get("source_role") or ""
        usable = (status in ("verified", "trial")
                  and role not in ("news_only", "registered_only"))
        src_usable[s.get("source_id")] = usable
        dbid = key_to_dbid.get(s.get("source_id"))
        if dbid is not None:
            src_usable[dbid] = usable
        if status == "verified":
            ver_active.add(rid)
            trial_active.add(rid)
        elif status == "trial":
            trial_active.add(rid)
        elif status in ("failed", "news_only"):
            experimental.add(rid)

    bcols = [r["batch_id"] for r in conn.execute(
        "SELECT batch_id FROM crawl_batches ORDER BY batch_id DESC LIMIT 2")]
    stable_scan, stable_usable = set(), set()
    stable_usable_sources = []
    run_states = {"source_recovered": [], "genuinely_new": [],
                  "duplicate_seen": [], "source_regressed": []}
    if len(bcols) == 2:
        b_old, b_new = bcols[1], bcols[0]
        ok_old, ok_new = {}, {}
        fail_old, fail_new = {}, {}
        for r in conn.execute(
                "SELECT source_id, items_found, failure_reason FROM crawl_logs "
                "WHERE batch_id=? AND source_id IS NOT NULL", (b_old,)):
            ok_old[r["source_id"]] = r["items_found"] or 0
            fail_old[r["source_id"]] = bool(r["failure_reason"] or "")
        for r in conn.execute(
                "SELECT source_id, items_found, items_new, failure_reason FROM crawl_logs "
                "WHERE batch_id=? AND source_id IS NOT NULL", (b_new,)):
            sid = r["source_id"]
            ok_new[sid] = r["items_found"] or 0
            fail_new[sid] = bool(r["failure_reason"] or "")
            old_f = ok_old.get(sid)
            if (old_f in (0, None) or fail_old.get(sid)) and (r["items_found"] or 0) > 0:
                run_states["source_recovered"].append(sid)
            elif (r["items_found"] or 0) == 0 and old_f and old_f > 0:
                run_states["source_regressed"].append(sid)
            elif (r["items_new"] or 0) > 0 and old_f and old_f > 0:
                run_states["genuinely_new"].append(sid)
            elif (r["items_found"] or 0) > 0 and (r["items_new"] or 0) == 0:
                run_states["duplicate_seen"].append(sid)
        reg_ok_old = {r["region_id"] for r in conn.execute(
            "SELECT s.region_id, MAX(l.items_found) f FROM crawl_logs l "
            "JOIN sources s USING(source_id) WHERE l.batch_id=? "
            "GROUP BY s.region_id HAVING f>0", (b_old,)) if r["region_id"] in reg_ids}
        reg_ok_new = {r["region_id"] for r in conn.execute(
            "SELECT s.region_id, MAX(l.items_found) f FROM crawl_logs l "
            "JOIN sources s USING(source_id) WHERE l.batch_id=? "
            "GROUP BY s.region_id HAVING f>0", (b_new,)) if r["region_id"] in reg_ids}
        stable_scan = reg_ok_old & reg_ok_new
        src_region = {key_to_dbid.get(s.get("source_id")): s["region_id"]
                      for s in cfg if key_to_dbid.get(s.get("source_id"))}
        for sid, found_new in ok_new.items():
            if not src_usable.get(sid):
                continue
            found_old = ok_old.get(sid, 0)
            if (found_new > 0 and found_old and found_old > 0
                    and not fail_new.get(sid) and not fail_old.get(sid)):
                stable_usable_sources.append(sid)
                stable_usable.add(src_region.get(sid))
    # 第十一轮八：stable_7d/30d真实规则（同一src_usable过滤条件）
    from datetime import datetime as _dtc
    btime = {r["batch_id"]: r["started_at"] for r in conn.execute(
        "SELECT batch_id, started_at FROM crawl_batches")}
    src_runs = {}
    for r in conn.execute(
            "SELECT source_id, batch_id, items_found, failure_reason FROM crawl_logs "
            "WHERE source_id IS NOT NULL ORDER BY batch_id"):
        sid = r["source_id"]
        ok = (r["items_found"] or 0) > 0 and not (r["failure_reason"] or "")
        src_runs.setdefault(sid, []).append((r["batch_id"], ok, btime.get(r["batch_id"])))
    stable_7d_sources, stable_30d_sources = [], []
    now_dt = _dtc.now()
    for sid, runs in src_runs.items():
        if not src_usable.get(sid) or not runs or not runs[-1][1]:
            continue
        ts_list = []
        for _, ok, ts in runs:
            try:
                ts_list.append((_dtc.strptime(ts[:19], "%Y-%m-%d %H:%M:%S"), ok))
            except Exception:
                continue
        if not ts_list:
            continue
        streak = 0
        for _, ok in ts_list:
            if not ok:
                streak += 1
            else:
                streak = 0
        if streak >= 2:
            continue
        recent7 = [(t, ok) for t, ok in ts_list if (now_dt - t).days <= 7]
        days_ok7 = {t.date() for t, ok in recent7 if ok}
        if len(days_ok7) >= 6 and (now_dt - ts_list[0][0]).days >= 7:
            stable_7d_sources.append(sid)
        recent30 = [(t, ok) for t, ok in ts_list if (now_dt - t).days <= 30]
        if recent30:
            rate = sum(1 for _, ok in recent30 if ok) / len(recent30)
            if rate >= 0.9 and (now_dt - ts_list[0][0]).days >= 30:
                stable_30d_sources.append(sid)
    stable_7d_regions = {src_region.get(sid) for sid in stable_7d_sources
                         if src_region.get(sid)}
    stable_30d_regions = {src_region.get(sid) for sid in stable_30d_sources
                          if src_region.get(sid)}
    key_by_dbid_v = {v: k for k, v in key_to_dbid.items()}
    stable_7d_keys = sorted(key_by_dbid_v.get(s, str(s)) for s in stable_7d_sources)
    stable_30d_keys = sorted(key_by_dbid_v.get(s, str(s)) for s in stable_30d_sources)
    two_run_keys = sorted(key_by_dbid_v.get(s, str(s)) for s in stable_usable_sources)
    src_ok_cur = {r["source_id"] for r in conn.execute(
        "SELECT source_id FROM crawl_logs WHERE batch_id=? AND items_found>0",
        (batch_id,))} if batch_id else set()
    usable_hit = {s["region_id"] for s in cfg
                  if s.get("enabled", True) and s["region_id"] in reg_ids
                  and src_usable.get(key_to_dbid.get(s.get("source_id")))
                  and key_to_dbid.get(s.get("source_id")) in src_ok_cur}
    usable_unc = reg_ids - usable_hit
    configured_unc = reg_ids - enabled
    operational_unc = reg_ids - cur_ok
    stable_unc = reg_ids - stable_usable

    stats = {
        "生成时间": _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
        "统计批次": batch_id,
        "1_registered_regions": {"n": len(registered), "list": name_list(registered)},
        "2_enabled_regions": {"n": len(enabled), "list": name_list(enabled)},
        "3_current_scan_success_regions": {"n": len(cur_ok), "list": name_list(cur_ok)},
        "3b_current_scan_zero_regions": {"n": len(cur_zero - cur_ok),
                                         "list": name_list(cur_zero - cur_ok)},
        "3c_current_scan_new_regions": {"n": len(cur_new), "list": name_list(cur_new)},
        "3d_current_scan_error_regions": {"n": len(cur_err), "list": name_list(cur_err)},
        "4_verified_active_regions": {"n": len(ver_active), "list": name_list(ver_active)},
        "5_trial_active_regions": {"n": len(trial_active), "list": name_list(trial_active)},
        "5b_enabled_experimental_regions": {"n": len(experimental),
                                            "list": name_list(experimental),
                                            "note": "enabled但验证failed——不计入可用覆盖"},
        "6_stable_scan_regions": {"n": len(stable_scan), "list": name_list(stable_scan),
                                  "note": "连续两批有返回（技术层，含experimental）"},
        "6b_two_run_usable_regions": {"n": len(stable_usable),
                                      "list": name_list(stable_usable),
                                      "source_keys": two_run_keys,
                                      "note": "来源级两轮连续可用（短期，非长期稳定）"},
        "6c_stable_7d_regions": {"n": len(stable_7d_regions), "list": name_list(stable_7d_regions),
                              "sources": stable_7d_keys, "note": "同src_usable过滤；观察中"},
        "6d_stable_30d_regions": {"n": len(stable_30d_regions), "list": name_list(stable_30d_regions),
                              "sources": stable_30d_keys, "note": "近30天成功率>=90%；观察中"},
        "7_historical_found_regions": {"n": len(hist_regions),
                                       "list": name_list(hist_regions)},
        "8a_configured_uncovered": {"n": len(configured_unc),
                                    "list": name_list(configured_unc)},
        "8b_current_operational_uncovered": {"n": len(operational_unc),
                                             "list": name_list(operational_unc)},
        "8c_usable_uncovered": {"n": len(usable_unc), "list": name_list(usable_unc)},
        "8d_stable_uncovered": {"n": len(stable_unc), "list": name_list(stable_unc)},
        "批次运行状态": {k: len(v) for k, v in run_states.items()},
        "批次运行状态_来源": run_states,
        "来源总数": len(cfg),
        "验证记录数": len(sv_list),
    }
    out = _P(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    for k, v in stats.items():
        if isinstance(v, dict) and "n" in v:
            print(k + ": " + str(v["n"]) + "/45")
        elif not isinstance(v, (dict, list)):
            print(k + ": " + str(v))


def cmd_enrich(args):
    """LLM政策信息富化（glm_simplified_enrichment_v1）。

    两级优先级：当天新增优先 → 历史积压（--new-first控制）。
    --dry-run只列选片不调用LLM；--max-cost/--limit到量即停；
    断点续跑：已用同版本成功处理且正文未变的政策自动跳过。
    """
    import json as _json
    from src.enrich_pipeline import EnrichPipeline
    db = args.db or str(settings.DATA_DIR / "policies_live.db")
    ep = EnrichPipeline(db, model=args.model, max_cost=args.max_cost,
                        max_items=args.limit)
    if args.dry_run:
        info = ep.dry_run(args.limit, new_first=not args.no_new_first,
                          include_weak=args.include_weak)
        print(_json.dumps(info, ensure_ascii=False, indent=1))
        return 0
    if args.backfill_issuers:
        r = ep.backfill_issuers(args.limit * 50 if args.limit else 500)
        print("发文单位确定性回填: scanned=%(scanned)s issuer_filled=%(issuer_filled)s "
              "dept_links=%(dept_links)s" % r)
        if not args.rebuild_site and not args.export_push:
            return 0
    result = ep.run(args.limit, new_first=not args.no_new_first,
                    retry_failed=args.retry_failed, run_trigger=args.trigger,
                    include_weak=args.include_weak,
                    concurrency=args.concurrency)
    print("富化完成: run_id=%(run_id)s" % result)
    print("  llm_used=%(llm_used)s attempted=%(attempted)s succeeded=%(succeeded)s "
          "failed=%(failed)s cached=%(cached)s pending=%(pending_nokey)s "
          "skipped=%(skipped)s" % {
              "llm_used": result.get("llm_used"),
              "attempted": result.get("attempted", 0),
              "succeeded": result.get("succeeded", 0),
              "failed": result.get("failed", 0),
              "cached": result.get("cached", 0),
              "pending_nokey": result.get("pending_nokey", 0),
              "skipped": result.get("skipped", 0)})
    if result.get("llm_used"):
        m = result.get("metrics") or {}
        print("  调用: http=%s 重试=%s 缓存命中=%s token(in/out)=%s/%s "
              "未知token事件=%s" % (
                  m.get("http_requests"), m.get("retries"), m.get("cache_hits"),
                  m.get("prompt_tokens"), m.get("completion_tokens"),
                  m.get("unknown_token_events")))
        print("  费用: %.6f %s (limit_reached=%s)" % (
            result.get("cost_total", 0.0), result.get("currency", "?"),
            result.get("limit_reached", "")))
    if args.rebuild_site:
        from src.build_policy_site import build_site
        out = build_site(db)
        print("  网页已重建: %s" % out)
    if args.export_push:
        _export_push_from_db(db, args.export_push)
    return 0


def _export_push_from_db(db: str, out_path: str):
    """推送候选导出（high/medium + 需核验强相关；默认不含low）。"""
    import json as _json
    import re as _re
    import sqlite3 as _sq
    conn = _sq.connect("file:%s?mode=ro" % db, uri=True)
    conn.row_factory = _sq.Row
    rows = conn.execute(
        """SELECT p.policy_id, p.title, p.canonical_url, p.published_at, p.relevance,
           p.issuer_names, p.classification_json, p.needs_review,
           p.content_completeness, p.summary, r.region_name
           FROM policies p JOIN regions r USING(region_id)
           WHERE p.processing_status='included' AND p.relevance IN ('A','B')
           ORDER BY p.first_seen_at DESC LIMIT 200""").fetchall()
    label = {"A": "high", "B": "medium", "C": "low"}
    out = []
    for row in rows:
        cj = {}
        try:
            cj = _json.loads(row["classification_json"] or "{}")
        except Exception:
            pass
        try:
            issuers = _json.loads(row["issuer_names"] or "[]")
        except Exception:
            issuers = []
        out.append({
            "policy_id": row["policy_id"],
            "title": row["title"],
            "region": row["region_name"],
            "issuers": issuers or "暂未识别",
            "published_at": row["published_at"] or "",
            "relevance": label.get(row["relevance"], row["relevance"]),
            "summary_or_reason": (row["summary"] or cj.get("reason") or
                                  "暂未识别")[:200],
            "tags": (cj.get("tags") or [])[:5],
            "needs_review": bool(row["needs_review"]),
            "url": row["canonical_url"],
        })
    conn.close()
    from pathlib import Path as _P
    _P(out_path).parent.mkdir(parents=True, exist_ok=True)
    _P(out_path).write_text(_json.dumps(out, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    print("  推送候选已导出: %s (%s条)" % (out_path, len(out)))


def cmd_daily(args):
    """第十一轮十一：统一每日运行入口（迁移检查→扫描→正文→分类→推送→摘要）。
    单实例锁：已有实例运行时安全退出码3。
    退出码：0成功 / 1失败 / 3已有实例。
    """
    import json as _json
    import os as _os
    import sqlite3 as _sq
    from datetime import datetime as _dt
    from pathlib import Path as _P
    from src import runlock
    from src.database import init_db
    db_path = args.db or str(settings.DATA_DIR / "policies_live.db")
    if not runlock.acquire(db_path):
        info = runlock.read_lock(db_path) or {}
        print("已有实例运行中(pid=%s, started=%s)，本次退出" %
              (info.get("pid"), info.get("started_at")))
        return 3
    rc = 0
    day = _dt.now().strftime("%Y-%m-%d")
    summary = {"date": day, "db": db_path}
    try:
        # 1 数据库迁移与完整性
        conn = init_db(db_path)
        ic = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if ic != "ok":
            raise RuntimeError("数据库完整性检查失败: %s" % ic)
        summary["integrity"] = ic
        conn.close()
        # 2-5 扫描+正文+失败重试；classify=False：旧v4分类器彻底退役
        # （上轮实测其与enrich并行每日额外付费~5次且产出无摘要/标签的v4版included，
        #  现由enrich独占LLM预算，见ZCODE_LLM_ENRICHMENT_REPORT第十二轮）
        import logging as _lg
        _lg.basicConfig(level=_lg.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[_lg.StreamHandler()])
        from src.pipeline import Pipeline
        p = Pipeline(db_path=db_path)
        # 用户决策（11-11）：取消每日LLM条数与费用限制——
        # daily全量消化当天新增+积压；安全依赖：断点续跑幂等+余额告警
        daily_max_items = int(_os.environ.get("LLM_MAX_ITEMS_PER_RUN", "1000000"))
        batch_id = p.run(trigger="daily", classify=False)
        summary["batch_id"] = batch_id
        c = p.conn
        # 统计
        q = lambda s, *a: c.execute(s, a).fetchone()[0]
        day_begin = day + " 00:00:00"
        summary.update({
            "new_discovered": q("SELECT COUNT(*) FROM discovered_items WHERE discovered_at>=?", day_begin),
            "new_candidates": q("SELECT COUNT(*) FROM policies WHERE first_seen_at>=?", day_begin),
            "body_ok": q("SELECT COUNT(*) FROM policies WHERE length(full_text)>100 AND first_seen_at>=?", day_begin),
            "body_fail": q("SELECT COUNT(*) FROM policies WHERE processing_status IN "
                           "('extract_failed_retryable','dead_letter') AND last_attempt_at>=?", day_begin),
            "llm_used": settings.LLM_ENABLED,
            "llm_calls_today": q("SELECT COUNT(*) FROM classification_history "
                                  "WHERE executed_at>=?", day_begin),
        })
        # 5.5 LLM信息富化（新增优先，剩余预算处理积压；无Key时安全跳过）
        if settings.LLM_ENABLED:
            try:
                from src.enrich_pipeline import EnrichPipeline
                ep = EnrichPipeline(db_path, max_items=daily_max_items,
                                    max_cost=float(
                                        _os.environ.get("LLM_MAX_BATCH_COST_DAILY",
                                                        "1000000")))
                # 无Key时run()内部安全返回；这里显式判断避免空跑
                enr = ep.run(limit=daily_max_items, new_first=True,
                             run_trigger="daily")
                summary["enrich"] = {
                    "run_id": enr.get("run_id"),
                    "attempted": enr.get("attempted", 0),
                    "succeeded": enr.get("succeeded", 0),
                    "failed": enr.get("failed", 0),
                    "cached": enr.get("cached", 0),
                    "cost_total": enr.get("cost_total", 0.0),
                    "currency": enr.get("currency"),
                    "limit_reached": enr.get("limit_reached", ""),
                }
                # 发文单位确定性回填（免费，无LLM）
                bf = ep.backfill_issuers()
                summary["enrich"]["issuer_backfill"] = bf
            except Exception as e:
                logger.exception("LLM富化失败(不阻塞daily): %s", e)
                summary["enrich"] = {"error": str(e)[:200]}
        else:
            summary["enrich"] = {"llm_ran": False,
                                 "note": "LLM未运行（未配置API Key）；待分类记录保留，不判为失败"}
        # 5.6 LLM故障专项识别（醒目呈现，曾因无告警致11-03/04两天全失败）
        try:
            balance_err = q("SELECT COUNT(*) FROM classification_history "
                            "WHERE executed_at>=? AND call_status="
                            "'insufficient_balance'", day_begin)
            filtered = q("SELECT COUNT(*) FROM classification_history "
                         "WHERE executed_at>=? AND call_status="
                         "'content_filtered'", day_begin)
            notes = []
            if balance_err:
                notes.append("LLM账户余额不足（429/1113）：%d次调用失败，请登录智谱"
                             "开放平台充值；充值后失败记录会自动重试" % balance_err)
            if filtered:
                notes.append("%d条正文被智谱内容安全拦截（1301），已转人工核验队列"
                             % filtered)
            if notes:
                summary["llm_balance_alert"] = "；".join(notes)
                summary["need_human"] = True
        except Exception as e:
            logger.warning("LLM故障检查失败(忽略): %s", e)
        batch_row = c.execute("SELECT status FROM crawl_batches WHERE batch_id=?",
                              (batch_id,)).fetchone()
        summary["batch_status"] = batch_row["status"] if batch_row else "?"
        # 失败来源
        summary["failed_sources"] = [
            {"source": r["source_key"] if "source_key" in r.keys() else r["source_id"],
             "reason": (r["failure_reason"] or "")[:80]}
            for r in c.execute(
                "SELECT s.source_key, l.failure_reason FROM crawl_logs l "
                "JOIN sources s USING(source_id) WHERE l.batch_id=? AND l.failure_reason!=''",
                (batch_id,))]
        # 7 重建静态网页（分类完成后生成）
        try:
            from src.build_policy_site import build_site
            site_out = build_site(db_path)
            summary["site"] = str(site_out)
        except Exception as e:
            logger.exception("网页重建失败(不阻塞daily): %s", e)
            summary["site"] = "ERROR: %s" % str(e)[:150]
        # 8 当日推送候选（high/medium + 需核验；low不推送）
        rep_dir = settings.DATA_DIR / "daily_reports"
        rep_dir.mkdir(parents=True, exist_ok=True)
        push_md = rep_dir / (day + "-push.md")
        levels = {"high": q("SELECT COUNT(*) FROM policies WHERE relevance='A' AND "
                            "processing_status='included' AND first_seen_at>=?", day_begin),
                  "medium": q("SELECT COUNT(*) FROM policies WHERE relevance='B' AND "
                              "processing_status='included' AND first_seen_at>=?", day_begin)}
        summary["push_high"] = levels["high"]
        summary["push_medium"] = levels["medium"]
        lines = ["# 每日推送候选 %s" % day, "",
                 "- high: %d / medium: %d" % (levels["high"], levels["medium"]), ""]
        for r in c.execute(
                """SELECT p.title, r.region_name, p.published_at, p.relevance,
                   p.canonical_url, p.needs_review, p.issuer_names, p.summary,
                   p.classification_json FROM policies p
                   JOIN regions r USING(region_id) WHERE p.relevance IN ('A','B')
                   AND p.processing_status='included' AND p.first_seen_at>=?
                   ORDER BY p.first_seen_at DESC LIMIT 50""", (day_begin,)):
            flag = " ⚠️需复核" if r["needs_review"] else ""
            try:
                issuers = "、".join(json.loads(r["issuer_names"] or "[]")[:3]) or "暂未识别"
            except Exception:
                issuers = "暂未识别"
            cj = {}
            try:
                cj = json.loads(r["classification_json"] or "{}")
            except Exception:
                pass
            smry = (r["summary"] or cj.get("reason") or "暂未识别")[:120]
            tags = "、".join((cj.get("tags") or [])[:4])
            lines.append("## [%s]%s %s" % (
                "HIGH" if r["relevance"] == "A" else "MED", flag, r["title"]))
            lines.append("- %s | %s | %s | %s | 原文: %s" % (
                r["region_name"], issuers, r["published_at"] or "-", smry, r["canonical_url"]))
            if tags:
                lines.append("- 标签: %s" % tags)
            lines.append("")
        push_md.write_text(chr(10).join(lines), encoding="utf-8")
        # 推送候选JSON（卡片字段：标题/地区/发文单位/日期/相关性/摘要/2-5标签/核验/链接）
        push_json = rep_dir / (day + "-push.json")
        _export_push_from_db(db_path, str(push_json))
        summary["push_json"] = str(push_json)
        # 覆盖
        cov_out = settings.DATA_DIR / "source_coverage_stats.json"
        summary["coverage_file"] = str(cov_out)
        summary["need_human"] = bool(summary["failed_sources"] or summary["body_fail"])
    except Exception as e:
        import traceback
        traceback.print_exc()
        summary["error"] = str(e)[:300]
        rc = 1
    finally:
        runlock.release(db_path)
    # 9 摘要JSON
    rep_dir = settings.DATA_DIR / "daily_reports"
    rep_dir.mkdir(parents=True, exist_ok=True)
    (rep_dir / (day + "-summary.json")).write_text(
        _json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print("")
    print("=== 每日运行摘要 ===")
    if summary.get("llm_balance_alert"):
        print("⚠️  %s" % summary["llm_balance_alert"])
    for k, v in summary.items():
        if k != "failed_sources" and k != "llm_balance_alert":
            print("%s: %s" % (k, v))
    if summary.get("failed_sources"):
        print("失败来源:")
        for f in summary["failed_sources"]:
            print("  - %s: %s" % (f["source"], f["reason"]))
    print("摘要: %s" % (rep_dir / (day + "-summary.json")))
    print("推送: %s" % (rep_dir / (day + "-push.md")))
    return rc


def cmd_schedule(args):
    import time
    try:
        import schedule as _s
    except ImportError:
        sys.exit("schedule未安装（pip install schedule），建议使用系统计划任务：见docs/RUNBOOK.md")
    logging.basicConfig(level=logging.INFO)
    from src.pipeline import Pipeline
    _s.every().day.at("08:00").do(
        lambda: Pipeline().run(trigger="scheduled"))
    print("已启动每日08:00定时采集，Ctrl+C退出")
    while True:
        _s.run_pending()
        time.sleep(60)


def main():
    ap = argparse.ArgumentParser(description="AI产业政策监控系统CLI v2")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="执行采集（自动续跑未完成任务）")
    r.add_argument("--sources", help="来源KEY或ID列表，逗号分隔")
    r.add_argument("--no-fetch", action="store_true", help="仅扫描+初筛")
    r.add_argument("--no-classify", action="store_true", help="跳过LLM分类")
    r.add_argument("--max-pages", type=int, default=None)
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("stats", help="数据库统计")
    s.set_defaults(func=cmd_stats)

    q = sub.add_parser("query", help="查询政策（默认仅正式收录）")
    q.add_argument("--region"); q.add_argument("--domain")
    q.add_argument("--relevance")
    q.add_argument("--stage", default="included",
                   help="included(默认)/classification_pending/review_pending/"
                        "fetch_pending/excluded/...")
    q.add_argument("--days", type=int); q.add_argument("--limit", type=int, default=20)
    q.add_argument("--urls", action="store_true")
    q.set_defaults(func=cmd_query)

    sh = sub.add_parser("show", help="查看单条政策（含来源/文件/分类历史）")
    sh.add_argument("policy_id", type=int)
    sh.set_defaults(func=cmd_show)

    rc = sub.add_parser("reclassify", help="重新分类")
    rc.add_argument("--ids", help="policy_id列表，逗号分隔")
    rc.add_argument("--pending", action="store_true", help="处理全部待分类/待复核")
    rc.add_argument("--limit", type=int)
    rc.set_defaults(func=cmd_reclassify)

    rv = sub.add_parser("review", help="人工审核（批准强制完整字段）")
    rv.add_argument("policy_id", type=int)
    rv.add_argument("decision", choices=["approve", "reject"])
    rv.add_argument("--reviewer", default="", help="审核人姓名（必填）")
    rv.add_argument("--note", default="", help="审核说明（必填）")
    rv.add_argument("--set", action="append", default=[],
                    help="补充字段 key=value：relevance/primary_domain/domains/"
                         "summary/evidence/tags")
    rv.set_defaults(func=cmd_review)

    srcp = sub.add_parser("sources", help="来源清单")
    srcp.add_argument("--region")
    srcp.add_argument("--all", action="store_true", help="含禁用来源")
    srcp.set_defaults(func=cmd_sources)

    v = sub.add_parser("verify", help="核验来源（严格标准+证据文件）")
    v.add_argument("--region"); v.add_argument("--force", action="store_true")
    v.add_argument("--include-disabled", action="store_true")
    v.set_defaults(func=cmd_verify)

    cov = sub.add_parser("coverage", help="生成来源覆盖七态统计(可重复)")
    cov.add_argument("--db", default=None, help="统计数据库路径(默认settings.DB_PATH)")
    cov.add_argument("--verification", default=None,
                     help="验证证据JSON(默认data/source_verification.json；缺失报错不回退)")
    cov.add_argument("--batch-id", type=int, default=None,
                     help="指定统计批次(默认最近批次)")
    cov.add_argument("--out", default=None, help="输出JSON路径(默认data/source_coverage_stats.json)")
    cov.set_defaults(func=cmd_coverage)

    pu = sub.add_parser("push", help="导出推送候选(high/medium)")
    pu.add_argument("--days", type=int, default=1, help="最近N天(1/7)")
    pu.add_argument("--level", default="all", choices=["high", "medium", "all"])
    pu.add_argument("--format", default="md", choices=["md", "json"])
    pu.add_argument("--out", default=None, help="输出文件路径")
    pu.set_defaults(func=cmd_push)

    da = sub.add_parser("daily", help="统一每日运行(锁保护+摘要+推送候选)")
    da.add_argument("--db", default=None, help="运行库(默认data/policies_live.db)")
    da.set_defaults(func=cmd_daily)

    en = sub.add_parser("enrich", help="LLM政策信息富化(新增优先+积压断点续跑)")
    en.add_argument("--db", default=None, help="数据库路径(默认data/policies_live.db)")
    en.add_argument("--limit", type=int, default=20, help="本批最多处理条数(默认20)")
    en.add_argument("--dry-run", action="store_true", help="只列选片，不调用LLM")
    en.add_argument("--no-new-first", action="store_true",
                    help="不优先当天新增（纯FIFO处理积压）")
    en.add_argument("--retry-failed", action="store_true",
                    help="包含classification_failed_retryable（默认已含）")
    en.add_argument("--max-cost", type=float, default=None,
                    help="本批费用上限(默认settings.LLM_MAX_BATCH_COST)")
    en.add_argument("--model", default=None, help="模型(默认settings.LLM_MODEL)")
    en.add_argument("--rebuild-site", action="store_true", help="完成后重建静态网页")
    en.add_argument("--export-push", default=None, metavar="FILE",
                    help="完成后导出推送候选JSON到指定路径")
    en.add_argument("--include-weak", action="store_true",
                    help="把L2弱信号层也送LLM（默认只跑L1强AI信号层）")
    en.add_argument("--concurrency", type=int, default=None,
                    help="LLM并发调用数（默认settings.LLM_CONCURRENCY=3；1为串行）")
    en.add_argument("--backfill-issuers", action="store_true",
                    help="只做发文单位确定性回填(不调用LLM)")
    en.add_argument("--trigger", default="manual", help=argparse.SUPPRESS)
    en.set_defaults(func=cmd_enrich)

    sc = sub.add_parser("schedule", help="每日定时运行")
    sc.set_defaults(func=cmd_schedule)

    args = ap.parse_args()
    rc = args.func(args)
    if isinstance(rc, int) and rc:
        sys.exit(rc)


if __name__ == "__main__":
    main()
