# -*- coding: utf-8 -*-
"""中国AI产业政策监控系统——静态阅读站点生成器。

设计要点（对应任务书第三节）：
- 只读访问政策数据库（SQLite URI mode=ro），绝不写入/清洗 policies_live.db；
- 输出纯静态 HTML/CSS/JS/JSON 到 data/policy_site/，无任何后端与构建链；
- 数据拆分：manifest.json / policies/index.json / policies/<id>.json /
  stats/summary.json / stats/coverage.json / runs/latest.json；
- 幂等：所有输出由数据库内容决定（generated_at 取自库内最大时间戳，非墙上时钟），
  同一数据库重复生成得到字节级一致的结果；不再存在的详情文件会被清理；
- 概念严格区分：发现记录(discovered_items) / 政策候选 / 正式A/B政策 /
  待确认政策 / 正文失败 / 分类待处理，绝不把候选数当正式政策数。

CLI：
    python -m src.build_policy_site [--db PATH] [--out DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

from src import settings

ROOT = settings.PROJECT_ROOT
ASSETS_DIR = ROOT / "src" / "site_assets"
DEFAULT_DB = ROOT / "data" / "policies_live.db"
DEFAULT_OUT = ROOT / "data" / "policy_site"

SCHEMA = 1

# 不进入列表/详情页的处理状态（仅在统计中如实计数）
# archived_incomplete：正文不可得已静默归档（用户决策11-11：只留标题链接，不披露）
HIDDEN_STATUSES = ("excluded", "duplicate_merged", "archived_incomplete")

DOMAIN_FALLBACK = {
    "01": "技术研发与创新支持",
    "02": "算力与基础设施",
    "03": "科技金融与产业支持",
    "04": "数据资源与AI安全治理",
    "05": "AI+应用与技术扩散",
    "99": "综合（多领域纲领性政策）",
}

STATUS_LABELS = {
    "fetch_pending": "待抓取正文",
    "extract_failed_retryable": "正文提取失败",
    "fetched": "已抓取正文",
    "classification_pending": "分类排队中",
    "classification_failed_retryable": "分类失败待重试",
    "review_pending": "待人工复核",
    "included": "已正式收录",
    "excluded": "已排除",
    "dead_letter": "死信（超过重试上限）",
    "duplicate_merged": "重复已合并",
    "archived_incomplete": "正文不可得（已归档）",
}

COMPLETENESS_LABELS = {
    "complete": "正文完整",
    "partial": "正文部分提取",
    "summary_only": "仅摘要无正文",
    "attachment_failed": "附件提取失败",
    "needs_ocr": "需OCR（图片型文件）",
    "text_truncated": "正文被截断",
    "incomplete": "正文不完整",
    "unknown": "完整性未知",
}

# 视为"处理失败"的完整性状态（首页失败计数用）
BAD_COMPLETENESS = ("attachment_failed", "incomplete", "needs_ocr", "text_truncated")

VERIFICATION_LABELS = {"verified": "已验证", "trial": "试运行", "failed": "未覆盖",
                       "unverified": "未验证"}

# v5：LLM富化等待态（网页必须明示"等待自动分析"，不得显示成已分类）
WAITING_AUTO_ANALYSIS = ("fetch_pending", "fetched", "classification_pending",
                         "classification_failed_retryable")


# ---------------------------------------------------------------- 基础工具
def _ro_conn(db_path: Path) -> sqlite3.Connection:
    """只读连接：URI mode=ro，写操作会直接报错，从机制上保证不写政策库。"""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _write_json(path: Path, obj) -> bool:
    """确定性写出JSON：字节相同则不重写（幂等，保留mtime）。返回是否写入。"""
    text = json.dumps(obj, ensure_ascii=False, indent=1) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return True


def _copy_asset(src: Path, dst: Path):
    if dst.exists() and dst.read_text(encoding="utf-8") == src.read_text(encoding="utf-8"):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return True


# 机关名质量校验：可信机关通常以固定后缀结尾、长度有限、不含动词性短语特征
_ISSUER_SUFFIXES = ("局", "委", "部", "厅", "府", "院", "办公室", "管理局", "管理委员会",
                    "委员会", "监管局", "统计局", "税务局", "财政局", "发改委", "集团",
                    "公司", "银行", "保险", "基金会", "联合会", "研究会", "科学院",
                    "工程院", "大学", "学院", "研究所", "研究院", "中心", "领导小组",
                    "指挥部", "国资委", "气象局", "邮政局", "知识产权局")


def _issuer_name_ok(name: str) -> bool:
    n = (name or "").strip()
    if not n or len(n) > 14:
        return False
    # 含明显正文特征的标点/动词短语，判为噪声
    NOISE_CHARS = "，。；：、（）()《》<>,"
    if any(ch in n for ch in NOISE_CHARS):
        return False
    return n.endswith(_ISSUER_SUFFIXES) or "办公室" in n or "委员会" in n


def _parse_json(text, default):
    try:
        v = json.loads(text) if text else None
        return v if isinstance(v, dict) else default
    except (ValueError, TypeError):
        return default


def _as_list(text) -> list:
    v = _parse_json(text, [])
    return v if isinstance(v, list) else []


def _date_part(ts) -> str:
    return str(ts or "")[:10]


# ---------------------------------------------------------------- 领域配置
def load_domain_names() -> dict:
    try:
        rules = settings.load_rules()
        doms = (rules or {}).get("domains") or {}
        return {str(k): str(v.get("name") or DOMAIN_FALLBACK.get(str(k), str(k)))
                for k, v in doms.items()}
    except Exception:
        return dict(DOMAIN_FALLBACK)


# ---------------------------------------------------------------- 分类展示
def bucket_of(row) -> str:
    """列表页状态桶：high / medium / low / review / classify / body_fail / dead /
    archived / other。

    low（relevance=C的included）保留在库与审计，正式政策列表默认不展示，
    但bucket标记使其可被筛选查看。archived_incomplete（正文不可得已静默归档）
    归入archived桶（不出现在正式列表，但不再是未知态）。
    """
    status = row["processing_status"] or ""
    if status == "included":
        rel = row["relevance"]
        if rel == "A":
            return "A"
        if rel == "B":
            return "B"
        if rel == "C":
            return "low"
        return "other"
    if row["needs_review"] or status == "review_pending":
        return "review"
    if status in ("classification_pending", "fetched", "fetch_pending",
                  "classification_failed_retryable"):
        return "classify"
    if status == "extract_failed_retryable":
        return "body_fail"
    if status == "dead_letter":
        return "dead"
    if status == "archived_incomplete":
        return "archived"
    return "other"


BUCKET_LABELS = {
    "A": "A类·high（直接相关）",
    "B": "B类·medium（重要间接相关）",
    "low": "low·低相关（保留审计）",
    "review": "待人工复核",
    "classify": "等待自动分析",
    "body_fail": "正文提取失败",
    "dead": "死信",
    "archived": "正文不可得（已归档）",
    "other": "其他",
}


def pending_reason(row) -> str:
    status = row["processing_status"] or ""
    if row["needs_review"] or status == "review_pending":
        base = "分类结果要求人工复核"
    elif status == "fetch_pending":
        base = "初筛候选，等待抓取正文"
    elif status == "fetched":
        base = "正文已抓取，等待自动分析（LLM富化排队中）"
    elif status == "classification_pending":
        base = "等待自动分析（LLM富化排队中或当日额度已用完）"
    elif status == "classification_failed_retryable":
        base = "自动分析失败，待重试"
    elif status == "extract_failed_retryable":
        base = "正文提取失败，待重试"
    elif status == "dead_letter":
        base = "超过最大重试次数（死信）"
    else:
        base = STATUS_LABELS.get(status, status or "未知状态")
    err = (row["last_error"] or "").strip()
    if err:
        base += f"：{err}"
    return base


# ---------------------------------------------------------------- 数据抓取
def _fetch_base_data(conn: sqlite3.Connection, domain_names: dict):
    regions = {r["region_id"]: {"id": r["region_id"], "name": r["region_name"],
                                "level": r["administrative_level"],
                                "parent": r["parent_region_id"]}
               for r in conn.execute(
                   "SELECT region_id, region_name, administrative_level, "
                   "parent_region_id FROM regions")}

    departments = {d["department_id"]: d["department_name"] for d in conn.execute(
        "SELECT department_id, department_name FROM departments")}

    sources = {s["source_id"]: dict(s) for s in conn.execute(
        "SELECT source_id, source_key, region_id, column_name, source_url, "
        "source_type, verification_status, last_checked_at, last_success_at, "
        "anomaly_note, enabled FROM sources")}

    domains_map: dict[int, list] = {}
    for r in conn.execute(
            "SELECT policy_id, domain_id, is_primary FROM policy_domains "
            "ORDER BY policy_id, domain_id"):
        domains_map.setdefault(r["policy_id"], []).append(
            {"id": r["domain_id"], "name": domain_names.get(r["domain_id"], r["domain_id"]),
             "primary": bool(r["is_primary"])})

    tags_map: dict[int, list] = {}
    for r in conn.execute(
            "SELECT pt.policy_id, t.tag_name FROM policy_tags pt "
            "JOIN tags t ON t.tag_id = pt.tag_id ORDER BY pt.policy_id, t.tag_name"):
        tags_map.setdefault(r["policy_id"], []).append(r["tag_name"])

    dept_map: dict[int, list] = {}
    for r in conn.execute(
            "SELECT pd.policy_id, pd.department_id, pd.is_lead, d.department_type "
            "FROM policy_departments pd JOIN departments d "
            "ON d.department_id = pd.department_id "
            "ORDER BY pd.policy_id, pd.is_lead DESC, pd.department_id"):
        name = departments.get(r["department_id"])
        if name:
            dept_map.setdefault(r["policy_id"], []).append(
                {"name": name, "lead": bool(r["is_lead"]),
                 "auto_created": r["department_type"] == "auto_created"})

    psrc_map: dict[int, list] = {}
    for r in conn.execute(
            "SELECT policy_id, source_id, discovered_url, discovered_at, is_canonical "
            "FROM policy_sources ORDER BY policy_id, source_id"):
        psrc_map.setdefault(r["policy_id"], []).append(dict(r))

    disc_map: dict[int, list] = {}
    for r in conn.execute(
            "SELECT policy_id, source_id, title, url, published_at, screen_result, "
            "screen_reason, discovered_at FROM discovered_items "
            "WHERE policy_id IS NOT NULL ORDER BY policy_id, discovered_at, item_id"):
        disc_map.setdefault(r["policy_id"], []).append(dict(r))

    files_map: dict[int, list] = {}
    for r in conn.execute(
            "SELECT policy_id, url, file_role, real_type, extracted_ok, fail_reason, "
            "quality_score, file_size FROM raw_files WHERE policy_id IS NOT NULL "
            "ORDER BY policy_id, attach_index, file_id"):
        files_map.setdefault(r["policy_id"], []).append(dict(r))

    # 每政策最近一次validated=1的LLM分类记录（模型/时间）
    hist_map: dict[int, dict] = {}
    for r in conn.execute(
            "SELECT policy_id, model, executed_at FROM classification_history "
            "WHERE validated=1 AND classification_mode='llm' ORDER BY history_id"):
        hist_map[r["policy_id"]] = {"model": r["model"],
                                    "executed_at": r["executed_at"]}

    return regions, sources, domains_map, tags_map, dept_map, psrc_map, disc_map, \
        files_map, hist_map


def _region_ref(regions, region_id):
    r = regions.get(region_id)
    if not r:
        return {"id": region_id, "name": region_id, "level": "unknown", "parent": None}
    return {"id": r["id"], "name": r["name"], "level": r["level"], "parent": r["parent"]}


def _truncate(text, limit: int = 160) -> str:
    """列表用截断（约120-180汉字），详情保留全文；不依赖CSS隐藏。"""
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    return t[: limit - 1].rstrip() + "…"


def _summary_text(row, clf) -> str:
    """真正的LLM政策摘要（仅summary字段）；官方摘录与相关性理由不得顶替摘要。"""
    for v in (clf.get("summary"), row["summary"]):
        v = (v or "").strip()
        if v:
            return v
    return ""


def _relevance_reason(row, clf) -> str:
    for v in (clf.get("reason"), row["classification_reason"]):
        v = (v or "").strip()
        if v:
            return v
    return ""


def _safe_url(url) -> str:
    u = str(url or "").strip()
    if u.lower().startswith(("http://", "https://")):
        return u
    return ""


def _preferred_official_url(row, psrc_list, disc_list, sources):
    """首选官方原文链接：canonical_url优先，其次is_canonical来源URL，再退发现URL。"""
    u = _safe_url(row["canonical_url"])
    if u:
        return u
    for ps in psrc_list or []:
        if ps["is_canonical"]:
            u = _safe_url(ps["discovered_url"])
            if u:
                return u
    for ps in psrc_list or []:
        u = _safe_url(ps["discovered_url"])
        if u:
            return u
    for d in disc_list or []:
        u = _safe_url(d["url"])
        if u:
            return u
    return ""


def build_policy_record(row, *, regions, sources, domains_map, tags_map, dept_map,
                        psrc_map, disc_map, files_map, with_detail: bool,
                        hist_map: dict = None):
    pid = row["policy_id"]
    clf = _parse_json(row["classification_json"], {})
    bucket = bucket_of(row)
    psrc_list = psrc_map.get(pid, [])
    disc_list = disc_map.get(pid, [])
    region = _region_ref(regions, row["region_id"])
    doms = domains_map.get(pid, [])
    primary = next((d["name"] for d in doms if d["primary"]), None) or \
        (domain_name(row["primary_domain"]) if row["primary_domain"] else None)
    official_url = _preferred_official_url(row, psrc_list, disc_list, sources)

    # 发文机关展示质量控制（v7）：auto_created的departments多为正文句子误提取，
    # 不可信；issuer_names未经核验。可信机关=非auto结构化机关+名称质量校验。
    # 原始提取结果保留在 issuers_raw（进"分类与数据详情"折叠区），不修改数据库。
    all_depts = dept_map.get(pid, [])
    credible = [d["name"] for d in all_depts if not d.get("auto_created")]
    issuers = [n for n in credible if _issuer_name_ok(n)]
    issuers_raw = [d["name"] for d in all_depts] or \
        [str(x) for x in _as_list(row["issuer_names"]) if str(x).strip()]

    completeness = row["content_completeness"] or "unknown"
    record = {
        "id": pid,
        "title": row["title"] or "（无标题）",
        "doc_number": row["document_number"] or "",
        "region": region,
        "issuers": issuers,
        "issuers_raw": issuers_raw if with_detail else [],
        "published_at": _date_part(row["published_at"]),
        "first_seen_at": str(row["first_seen_at"] or ""),
        "bucket": bucket,
        "status": row["processing_status"] or "",
        "status_label": STATUS_LABELS.get(row["processing_status"],
                                          row["processing_status"] or "未知"),
        "relevance": row["relevance"],
        "relevance_label": {"A": "high（直接相关）", "B": "medium（重要间接相关）",
                            "C": "low（低相关，保留审计）"}.get(
            row["relevance"], ""),
        "primary_domain": primary,
        "domains": doms,
        "tags": tags_map.get(pid, []),
        "summary": _truncate(_summary_text(row, clf)) if not with_detail
                   else _summary_text(row, clf),
        "official_excerpt": _truncate(row["official_summary"] or "") if not with_detail
                            else (row["official_summary"] or ""),
        "reason": _relevance_reason(row, clf),
        "completeness": completeness,
        "completeness_label": COMPLETENESS_LABELS.get(completeness, completeness),
        "needs_review": bool(row["needs_review"]),
        "pending_reason": pending_reason(row) if bucket not in ("A", "B") else "",
        "has_full_text": bool((row["full_text"] or "").strip()),
        "classification_mode": row["classification_mode"] or "",
        "classification_version": row["classification_version"] or "",
        "official_url": official_url,
        "error": (row["last_error"] or "").strip(),
    }
    if not with_detail:
        return record

    # ---- 详情专有字段 ----
    attachments = []
    for f in files_map.get(pid, []):
        if f["file_role"] and f["file_role"] != "main":
            attachments.append({
                "url": _safe_url(f["url"]),
                "type": f["real_type"] or "",
                "ok": bool(f["extracted_ok"]),
                "fail_reason": (f["fail_reason"] or "").strip(),
            })
    main_files = [f for f in files_map.get(pid, []) if not f["file_role"]
                  or f["file_role"] == "main"]
    source_cols = []
    for ps in psrc_list:
        s = sources.get(ps["source_id"], {})
        source_cols.append({
            "source_key": s.get("source_key") or f"source-{ps['source_id']}",
            "column": s.get("column_name") or "",
            "discovered_url": _safe_url(ps["discovered_url"]),
            "discovered_at": str(ps["discovered_at"] or ""),
            "is_canonical": bool(ps["is_canonical"]),
        })
    discoveries = []
    for d in disc_list:
        s = sources.get(d["source_id"], {})
        discoveries.append({
            "source_key": s.get("source_key") or f"source-{d['source_id']}",
            "column": s.get("column_name") or "",
            "screen_result": d["screen_result"] or "",
            "screen_reason": (d["screen_reason"] or "").strip(),
            "discovered_at": str(d["discovered_at"] or ""),
            "url": _safe_url(d["url"]),
        })
    # 最近一次成功LLM分类的模型与时间（详情页"分类模型和分类时间"）
    hist = (hist_map or {}).get(pid)
    record.update({
        "full_text": row["full_text"] or "",
        "official_summary": row["official_summary"] or "",
        "evidence": [str(e) for e in (clf.get("evidence") or []) if str(e).strip()],
        "classified_at": (str(hist["executed_at"])[:19] if hist else ""),
        "classification_model": (hist["model"] or "" if hist else ""),
        "enrichment_version": clf.get("enrichment_version") or "",
        "attachments": attachments,
        "main_files": [{"type": f["real_type"] or "", "ok": bool(f["extracted_ok"]),
                        "quality": f["quality_score"],
                        "fail_reason": (f["fail_reason"] or "").strip()} for f in main_files],
        "sources": source_cols,
        "discoveries": discoveries,
        "unprocessed_attachments": [str(x) for x in
                                    _as_list(row["unprocessed_attachments"])],
        "first_seen_full": str(row["first_seen_at"] or ""),
        "last_checked": str(row["last_checked_at"] or "") if "last_checked_at" in row.keys()
        else "",
    })
    return record


_domain_names_cache = {}


def domain_name(domain_id):
    return _domain_names_cache.get(str(domain_id), str(domain_id))


# ---------------------------------------------------------------- 统计
def build_summary(conn, data_date, domain_names):
    q1 = lambda sql, *a: conn.execute(sql, a).fetchone()[0]

    discovered_total = q1("SELECT COUNT(*) FROM discovered_items")
    discovered_by_result = {r["screen_result"]: r["n"] for r in conn.execute(
        "SELECT screen_result, COUNT(*) n FROM discovered_items GROUP BY screen_result")}
    candidates_pending = q1(
        "SELECT COUNT(*) FROM discovered_items WHERE screen_result IN "
        "('candidate','uncertain') AND COALESCE(process_state,'') != 'done'")

    policies_total = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status NOT IN (?,?,?)",
        *HIDDEN_STATUSES)
    included_total = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included'")
    included_a = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
        "AND relevance='A'")
    included_b = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
        "AND relevance='B'")
    included_low = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
        "AND relevance='C'")
    # v5：等待LLM处理 / LLM失败待重试 分开（首页明确区分）
    wait_llm = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status IN "
        "('fetched','classification_pending')")
    llm_retry = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status="
        "'classification_failed_retryable'")
    llm_classified_total = q1(
        "SELECT COUNT(*) FROM policies WHERE classification_mode='llm' "
        "AND classification_status='classified' "
        "AND processing_status NOT IN (?,?,?)", *HIDDEN_STATUSES)
    review_pending = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status NOT IN (?,?,?) "
        "AND (needs_review=1 OR processing_status='review_pending')", *HIDDEN_STATUSES)
    needs_review = q1(
        "SELECT COUNT(*) FROM policies WHERE needs_review=1 "
        "AND processing_status NOT IN (?,?,?)", *HIDDEN_STATUSES)
    classify_pending = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status IN "
        "('fetch_pending','fetched','classification_pending',"
        "'classification_failed_retryable')")
    body_fail = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status="
        "'extract_failed_retryable' OR (content_completeness IS NOT NULL AND "
        "content_completeness IN (?,?,?,?))", *BAD_COMPLETENESS)
    # 互斥口径（v4评审）：抓取重试与完整性异常分开，异常再按归属拆分，
    # 避免首页 153+561+85 的重复计数误导。
    fetch_retry = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status="
        "'extract_failed_retryable'")
    anomaly_total = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status NOT IN (?,?,?) AND "
        "content_completeness IN (?,?,?,?)", *HIDDEN_STATUSES, *BAD_COMPLETENESS)
    anomaly_in_review = q1(
        "SELECT COUNT(*) FROM policies WHERE content_completeness IN (?,?,?,?) AND "
        "(needs_review=1 OR processing_status='review_pending')", *BAD_COMPLETENESS)
    anomaly_in_fetch_retry = q1(
        "SELECT COUNT(*) FROM policies WHERE content_completeness IN (?,?,?,?) AND "
        "processing_status='extract_failed_retryable'", *BAD_COMPLETENESS)
    summary_only = q1(
        "SELECT COUNT(*) FROM policies WHERE content_completeness='summary_only'")
    excluded_total = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='excluded'")
    duplicate_merged = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='duplicate_merged'")
    dead_letter = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='dead_letter'")

    today_new = q1(
        "SELECT COUNT(*) FROM policies WHERE date(first_seen_at)=? "
        "AND processing_status NOT IN (?,?,?)", data_date, *HIDDEN_STATUSES)
    new_7d = q1(
        "SELECT COUNT(*) FROM policies WHERE date(first_seen_at) >= date(?, '-6 day') "
        "AND date(first_seen_at) <= ? AND processing_status NOT IN (?,?,?)",
        data_date, data_date, *HIDDEN_STATUSES)
    included_today = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
        "AND date(first_seen_at)=?", data_date)
    included_a_today = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
        "AND relevance='A' AND date(first_seen_at)=?", data_date)
    included_b_today = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
        "AND relevance='B' AND date(first_seen_at)=?", data_date)
    # 近7日收录统计（SQLite日期计算，无浏览器时区偏移；窗口=[data_date-6, data_date]）
    included_a_7d = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
        "AND relevance='A' AND date(first_seen_at) >= date(?, '-6 day') "
        "AND date(first_seen_at) <= ?", data_date, data_date)
    included_b_7d = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
        "AND relevance='B' AND date(first_seen_at) >= date(?, '-6 day') "
        "AND date(first_seen_at) <= ?", data_date, data_date)
    included_total_7d = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
        "AND date(first_seen_at) >= date(?, '-6 day') "
        "AND date(first_seen_at) <= ?", data_date, data_date)
    pending_today = q1(
        "SELECT COUNT(*) FROM policies WHERE processing_status NOT IN "
        "('included','excluded','duplicate_merged') AND date(first_seen_at)=?",
        data_date)

    domains_count = {}
    for r in conn.execute(
            "SELECT pd.domain_id, COUNT(DISTINCT p.policy_id) n FROM policies p "
            "JOIN policy_domains pd ON pd.policy_id = p.policy_id "
            "WHERE p.processing_status='included' GROUP BY pd.domain_id "
            "ORDER BY pd.domain_id"):
        domains_count[r["domain_id"]] = {"name": domain_names.get(
            r["domain_id"], r["domain_id"]), "count": r["n"]}

    batch = conn.execute(
        "SELECT batch_id, started_at, finished_at, trigger, status FROM crawl_batches "
        "ORDER BY batch_id DESC LIMIT 1").fetchone()

    return {
        "schema": SCHEMA,
        "data_date": data_date,
        "latest_batch": dict(batch) if batch else None,
        "counts": {
            "discovered_total": discovered_total,
            "discovered_by_result": {
                "candidate": discovered_by_result.get("candidate", 0),
                "uncertain": discovered_by_result.get("uncertain", 0),
                "excluded": discovered_by_result.get("excluded", 0),
                "duplicate": discovered_by_result.get("duplicate", 0)},
            "candidates_pending": candidates_pending,
            "policies_total": policies_total,
            "included_total": included_total,
            "included_a": included_a,
            "included_b": included_b,
            "included_low": included_low,
            "llm_classified_total": llm_classified_total,
            "wait_llm": wait_llm,
            "llm_retry": llm_retry,
            "review_pending": review_pending,
            "needs_review": needs_review,
            "classify_pending": classify_pending,
            "body_fail": body_fail,
            "fetch_retry": fetch_retry,
            "anomaly_total": anomaly_total,
            "anomaly_in_review": anomaly_in_review,
            "anomaly_in_fetch_retry": anomaly_in_fetch_retry,
            "summary_only": summary_only,
            "excluded_total": excluded_total,
            "duplicate_merged": duplicate_merged,
            "dead_letter": dead_letter,
            "today_new": today_new,
            "new_7d": new_7d,
            "included_today": included_today,
            "included_a_today": included_a_today,
            "included_b_today": included_b_today,
            "included_a_7d": included_a_7d,
            "included_b_7d": included_b_7d,
            "included_total_7d": included_total_7d,
            "pending_today": pending_today,
            "domains": domains_count,
        },
    }


# ---------------------------------------------------------------- 覆盖率
def build_coverage(conn, domain_names_unused, sources, regions):
    # 每个来源最近一次日志 + 成功/观察天数
    last_log = {}
    for r in conn.execute(
            "SELECT l.* FROM crawl_logs l JOIN (SELECT source_id, MAX(log_id) mid "
            "FROM crawl_logs GROUP BY source_id) m ON l.log_id = m.mid"):
        last_log[r["source_id"]] = dict(r)

    day_rows = conn.execute(
        "SELECT l.source_id, date(l.run_at) d, MAX(CASE WHEN COALESCE(l.failure_reason,'')"
        "='' THEN 1 ELSE 0 END) ok FROM crawl_logs l GROUP BY l.source_id, date(l.run_at)"
    ).fetchall()
    success_days: dict[int, set] = {}
    observed_days: dict[int, set] = {}
    all_days = set()
    for r in day_rows:
        observed_days.setdefault(r["source_id"], set()).add(r["d"])
        all_days.add(r["d"])
        if r["ok"]:
            success_days.setdefault(r["source_id"], set()).add(r["d"])

    window_days = len(all_days)
    window_note = (f"系统连续运行观察期共 {window_days} 天（不足7天），stable_7d/stable_30d "
                   f"均在观察中，暂不下结论" if window_days < 7 else
                   f"观察窗口 {window_days} 天")

    def stable_flag(source_id, n_days):
        if window_days < n_days:
            return "observing"
        obs = observed_days.get(source_id, set())
        suc = success_days.get(source_id, set())
        if not obs:
            return "observing"
        return "yes" if suc >= obs else "no"

    def source_entry(s):
        sid = s["source_id"]
        lg = last_log.get(sid)
        obs = len(observed_days.get(sid, set()))
        suc = len(success_days.get(sid, set()))
        return {
            "id": sid,
            "key": s.get("source_key") or f"source-{sid}",
            "column": s.get("column_name") or "",
            "url": _safe_url(s.get("source_url")),
            "type": s.get("source_type") or "",
            "verification": s.get("verification_status") or "unverified",
            "verification_label": VERIFICATION_LABELS.get(
                s.get("verification_status"), s.get("verification_status") or ""),
            "enabled": bool(s.get("enabled", 1)),
            "last_checked_at": s.get("last_checked_at"),
            "last_success_at": s.get("last_success_at"),
            "anomaly_note": s.get("anomaly_note") or "",
            "last_run": ({
                "batch_id": lg["batch_id"], "run_at": lg["run_at"],
                "found": lg["items_found"] or 0, "new": lg["items_new"] or 0,
                "candidates": lg["candidates"] or 0, "failed": lg["failed"] or 0,
                "reason": (lg["failure_reason"] or "").strip(),
                "anomaly": (lg["anomaly"] or "").strip(),
            } if lg else None),
            "success_days": suc,
            "observed_days": obs,
            "stable_7d": stable_flag(sid, 7),
            "stable_30d": stable_flag(sid, 30),
        }

    region_entries = []
    counts = {"covered": 0, "trial": 0, "uncovered": 0}
    by_region: dict[str, list] = {}
    for s in sources.values():
        by_region.setdefault(s["region_id"], []).append(source_entry(s))

    for rid in sorted(by_region.keys(),
                      key=lambda x: (regions[x]["name"] != "中央", regions[x]["name"])):
        meta = regions[rid]
        srcs = sorted(by_region[rid], key=lambda s: (s["verification"] != "failed",
                                                     s["key"]))
        has_success = any(s["last_success_at"] for s in srcs)
        any_trial = any(s["verification"] == "trial" for s in srcs)
        if has_success:
            status = "covered"
        elif any_trial:
            status = "trial"
        else:
            status = "uncovered"
        if meta["level"] != "central":
            counts[status] += 1
        region_entries.append({
            "region": _region_ref(regions, rid),
            "status": status,
            "status_label": {"covered": "已覆盖", "trial": "试运行",
                             "uncovered": "未覆盖"}[status],
            "sources": srcs,
        })

    central = next((e for e in region_entries if e["region"]["level"] == "central"), None)
    local = [e for e in region_entries if e["region"]["level"] != "central"]
    totals = {
        "regions_local": len(local),
        "covered": counts["covered"],
        "trial": counts["trial"],
        "uncovered": counts["uncovered"],
        "sources_total": len(sources),
        "sources_verified": sum(1 for s in sources.values()
                                if s.get("verification_status") == "verified"),
        "sources_trial": sum(1 for s in sources.values()
                             if s.get("verification_status") == "trial"),
        "sources_failed": sum(1 for s in sources.values()
                              if s.get("verification_status") == "failed"),
    }
    return {
        "schema": SCHEMA,
        "window": {"observed_days": window_days,
                   "stable_7d_available": window_days >= 7,
                   "stable_30d_available": window_days >= 30,
                   "note": window_note},
        "totals": totals,
        "central": central,
        "regions": local,
    }


# ---------------------------------------------------------------- 运行状态
def build_runs_latest(conn, data_date):
    batch = conn.execute(
        "SELECT batch_id, started_at, finished_at, trigger, status, notes "
        "FROM crawl_batches ORDER BY batch_id DESC LIMIT 1").fetchone()
    result = {"schema": SCHEMA, "data_date": data_date, "batch": None,
              "failures": [], "zero_results": [], "stats": {}, "daily_report": None}
    if not batch:
        return result
    bid = batch["batch_id"]
    logs = conn.execute(
        "SELECT l.*, s.column_name, s.source_key, s.verification_status, "
        "s.region_id AS src_region_id FROM crawl_logs l "
        "LEFT JOIN sources s ON s.source_id = l.source_id WHERE l.batch_id=? "
        "ORDER BY l.log_id", (bid,)).fetchall()
    totals = {"sources": len(logs), "found": 0, "new": 0, "candidates": 0,
              "failed_sources": 0, "zero_sources": 0}
    for lg in logs:
        totals["found"] += lg["items_found"] or 0
        totals["new"] += lg["items_new"] or 0
        totals["candidates"] += lg["candidates"] or 0
        reason = (lg["failure_reason"] or "").strip()
        anomaly = (lg["anomaly"] or "").strip()
        if reason or anomaly or (lg["failed"] or 0) > 0:
            totals["failed_sources"] += 1
            # source_id为空的续跑统计日志：不显示内部“source-None”标识
            key = lg["source_key"] if lg["source_key"] else ""
            column = lg["column_name"] or ("续跑处理阶段" if not lg["source_key"]
                                           else "")
            result["failures"].append({
                "source_key": key,
                "column": column,
                "region_id": lg["src_region_id"] or "",
                "reason": reason[:200], "anomaly": anomaly[:200],
                "found": lg["items_found"] or 0})
        elif (lg["items_found"] or 0) == 0:
            totals["zero_sources"] += 1
            result["zero_results"].append({
                "source_key": lg["source_key"] or "",
                "column": lg["column_name"] or "",
                "verification": lg["verification_status"] or ""})
    result["batch"] = dict(batch)
    result["stats"] = totals

    report_path = settings.DATA_DIR / "daily_reports" / f"{data_date}-summary.json"
    if report_path.exists():
        try:
            result["daily_report"] = _parse_json(
                report_path.read_text(encoding="utf-8"), None)
        except OSError:
            result["daily_report"] = None
    return result


# ---------------------------------------------------------------- 主构建
def build_site(db_path=None, out_dir=None) -> Path:
    global _domain_names_cache
    db = Path(db_path) if db_path else Path(
        os.environ.get("POLICY_DB_PATH") or DEFAULT_DB)
    out = Path(out_dir) if out_dir else DEFAULT_OUT
    if not db.exists():
        print(f"[site] 数据库不存在: {db}", file=sys.stderr)
        raise SystemExit(2)

    domain_names = load_domain_names()
    _domain_names_cache = domain_names

    conn = _ro_conn(db)
    try:
        (regions, sources, domains_map, tags_map, dept_map,
         psrc_map, disc_map, files_map, hist_map) = _fetch_base_data(conn, domain_names)

        # 数据日期与生成时间全部取自库内数据（幂等关键，不用墙上时钟）
        data_date_row = conn.execute(
            "SELECT MAX(d) FROM (SELECT date(first_seen_at) d FROM policies "
            "UNION ALL SELECT date(finished_at) d FROM crawl_batches "
            "WHERE finished_at IS NOT NULL)").fetchone()
        data_date = (data_date_row[0] or "1970-01-01")
        generated_row = conn.execute(
            "SELECT MAX(t) FROM (SELECT MAX(updated_at) t FROM policies "
            "UNION ALL SELECT MAX(finished_at) t FROM crawl_batches "
            "WHERE finished_at IS NOT NULL)").fetchone()
        generated_at = generated_row[0] or ""

        rows = conn.execute(
            "SELECT * FROM policies WHERE processing_status NOT IN (?,?,?) "
            "ORDER BY policy_id", HIDDEN_STATUSES).fetchall()
        index_records, detail_records = [], {}
        for row in rows:
            rec = build_policy_record(
                row, regions=regions, sources=sources, domains_map=domains_map,
                tags_map=tags_map, dept_map=dept_map, psrc_map=psrc_map,
                disc_map=disc_map, files_map=files_map, with_detail=False)
            index_records.append(rec)
            detail_records[row["policy_id"]] = build_policy_record(
                row, regions=regions, sources=sources, domains_map=domains_map,
                tags_map=tags_map, dept_map=dept_map, psrc_map=psrc_map,
                disc_map=disc_map, files_map=files_map, with_detail=True,
                hist_map=hist_map)

        # 稳定排序：发布日期倒序（空在后）→ 首次发现倒序 → id倒序
        def sort_key(r):
            return (r["published_at"] or "0000-00-00",
                    r["first_seen_at"] or "", r["id"])
        index_records.sort(key=sort_key, reverse=True)

        summary = build_summary(conn, data_date, domain_names)
        coverage = build_coverage(conn, domain_names, sources, regions)
        runs_latest = build_runs_latest(conn, data_date)
    finally:
        conn.close()

    # ---- facets（筛选项，来自实际数据）----
    region_facets = {}
    dept_facets = {}
    for r in index_records:
        region_facets[r["region"]["id"]] = r["region"]["name"]
        for issuer in r["issuers"]:
            dept_facets[issuer] = dept_facets.get(issuer, 0) + 1
    manifest = {
        "schema": SCHEMA,
        "generated_at": generated_at,
        "data_date": data_date,
        "db": {"file": db.name, "path": str(db)},
        "counts": summary["counts"],
        "domains": domain_names,
        "buckets": BUCKET_LABELS,
        "facets": {
            "regions": [{"id": k, "name": v} for k, v in
                        sorted(region_facets.items(), key=lambda x: x[1])],
            "departments": [{"name": k, "count": v} for k, v in
                            sorted(dept_facets.items(), key=lambda x: (-x[1], x[0]))],
        },
    }

    # ---- 写文件 ----
    # 内容hash版本号：app.js/style.css变更后新开页面即加载新版（缓存破解）
    def _content_hash(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:8]

    js_hash = _content_hash(ASSETS_DIR / "app.js") if (ASSETS_DIR / "app.js").exists() else ""
    css_hash = _content_hash(ASSETS_DIR / "style.css") if (ASSETS_DIR / "style.css").exists() else ""
    for name in ("index.html", "app.js", "style.css"):
        src = ASSETS_DIR / name
        if not src.exists():
            print(f"[site] 缺少静态资源 {src}", file=sys.stderr)
            raise SystemExit(2)
        if name == "index.html":
            html = src.read_text(encoding="utf-8")
            html = re.sub(r"(style\.css\?v=)[0-9a-z]+", rf"\g<1>{css_hash}", html)
            html = re.sub(r"(app\.js\?v=)[0-9a-z]+", rf"\g<1>{js_hash}", html)
            out.mkdir(parents=True, exist_ok=True)
            dst = out / name
            if not (dst.exists() and dst.read_text(encoding="utf-8") == html):
                dst.write_text(html, encoding="utf-8")
        else:
            _copy_asset(src, out / name)

    _write_json(out / "manifest.json", manifest)
    _write_json(out / "policies" / "index.json", {
        "schema": SCHEMA, "generated_at": generated_at, "data_date": data_date,
        "policies": index_records})
    for pid, rec in detail_records.items():
        _write_json(out / "policies" / f"{pid}.json", rec)
    _write_json(out / "stats" / "summary.json", summary)
    _write_json(out / "stats" / "coverage.json", coverage)
    _write_json(out / "runs" / "latest.json", runs_latest)

    # 清理不再存在的详情文件（幂等：不残留旧数据）
    keep = {f"{pid}.json" for pid in detail_records} | {"index.json"}
    pol_dir = out / "policies"
    if pol_dir.exists():
        for f in pol_dir.glob("*.json"):
            if f.name not in keep:
                f.unlink()

    print(f"[site] 已生成 {out}：政策 {len(index_records)} 条（A {summary['counts']['included_a']}"
          f" / B {summary['counts']['included_b']} / 待确认相关 "
          f"{summary['counts']['review_pending'] + summary['counts']['classify_pending']}"
          f"+{summary['counts']['body_fail']}），数据日期 {data_date}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="生成政策阅读静态站点（只读数据库）")
    ap.add_argument("--db", default=None, help="政策SQLite路径（默认 data/policies_live.db）")
    ap.add_argument("--out", default=None, help="输出目录（默认 data/policy_site）")
    args = ap.parse_args()
    build_site(args.db, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
