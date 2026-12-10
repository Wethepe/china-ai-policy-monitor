# -*- coding: utf-8 -*-
"""采集处理管线 v2。

整改对应：
- P1-3 状态机：发现去重(discovered_items唯一键)与处理完成(状态机)彻底分离。
  fetch_pending / classification_pending 队列每轮自动续跑；
  提取与分类独立重试计数、next_retry_at、有限次数后 dead_letter；
  单条政策的状态+关联+日志在事务中提交。
- P0-1 TEST MODE隔离：rule_test 只到 classification_pending/review_pending，
  永不 included；included 仅允许 mode=llm 且 evidence 校验通过，或人工 approved。
- P1-4 去重：dedupe.find_duplicate 分层；命中层1-4合并来源不建新主体；
  层5/冲突 => review_pending。
- P1-5 重分类：_apply_classification 单事务原子替换领域/标签；分类历史落库。
- P1-8 元数据：文号/机关/联合发文/日期解析；raw_files 逐件记录；
  成功入库同一事务回填 discovered_items.policy_id。
- P2-6 批次：done/partial_failed/failed；0条/骤降/selector失效 => 来源异常记录。
"""
import json
import logging
import re
import sqlite3
from datetime import datetime

from src import settings
from src.classifier import Classifier
from src.crawlers import get_crawler
from src.database import init_db, now_iso, now_iso_plus_seconds
from src.dedupe import find_duplicate, merge_source_into_policy
from src.extractor import (extract_by_url, extract_attachment, content_fingerprint,
                           MAX_ATTACH_COUNT)
from src.metadata import parse_policy_metadata
from src.screener import Screener

logger = logging.getLogger(__name__)

# 列表数量骤降阈值：低于历史中位数的此比例 => 异常
DROP_RATIO_ALERT = 0.3


class Pipeline:
    def __init__(self, db_path=None):
        self.db_path = str(db_path or settings.DB_PATH)
        self.conn: sqlite3.Connection = init_db(self.db_path)
        self.rules = settings.load_rules()
        self.screener = Screener(self.rules)
        self.classifier = Classifier(self.rules, db_path=self.db_path)
        self._ensure_master_data()

    # ================= 主入口 =================
    def run(self, source_ids=None, max_pages=None, fetch=True, classify=True,
            trigger="manual", resume=True) -> int:
        cur = self.conn.execute(
            "INSERT INTO crawl_batches(started_at, trigger, status) VALUES(?,?,'running')",
            (now_iso(), trigger))
        batch_id = cur.lastrowid
        self.conn.commit()

        sources = self._load_sources(source_ids)
        had_failure = False
        for src in sources:
            try:
                ok = self._process_source(src, batch_id, max_pages, fetch, classify)
                if not ok:
                    had_failure = True
            except Exception as e:
                logger.exception("来源处理失败 %s: %s", src["source_key"], e)
                self._log_batch(batch_id, src["source_id"],
                                failure_reason=f"{type(e).__name__}: {e}")
                had_failure = True

        # 续跑队列：本轮没扫到的来源的未完成任务（--no-fetch后补抓等场景）
        if resume:
            try:
                resume_stats = self._resume_pending(fetch=fetch, classify=classify)
                if isinstance(resume_stats, dict):
                    self._log_batch_summary(batch_id, resume_stats)
                    n_fail = int(resume_stats.get("failed", 0) or 0)
                    n_dead = int(resume_stats.get("dead", 0) or 0)
                    if n_fail > 0 or n_dead > 0:
                        had_failure = True
            except Exception as e:
                logger.exception("续跑队列失败: %s", e)
                had_failure = True

        # 复验P1-8：存在任何到期未完成的失败任务 => partial_failed
        # （第三轮#4整改：dead_letter是终态——重试已耗尽、不再有next_retry，
        #   不应计入"到期未完成"；否则历史死信让批次永久partial_failed，
        #   监控信号失效。终态死信由dead_letter计数单独呈现。）
        overdue_failed = self.conn.execute(
            "SELECT COUNT(*) FROM policies WHERE processing_status IN "
            "('extract_failed_retryable','classification_failed_retryable') "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?)", (now_iso(),)).fetchone()[0]
        if overdue_failed > 0:
            had_failure = True
        status = "partial_failed" if had_failure else "done"
        self.conn.execute(
            "UPDATE crawl_batches SET finished_at=?, status=? WHERE batch_id=?",
            (now_iso(), status, batch_id))
        self.conn.commit()
        return batch_id

    # ================= 扫描+初筛 =================
    def _process_source(self, src: sqlite3.Row, batch_id: int, max_pages,
                        fetch: bool, classify: bool) -> bool:
        sid = src["source_id"]
        try:
            extra = (json.loads(src["notes"] or "{}") or {}).get("extra", {})
        except json.JSONDecodeError:
            extra = {}
        src_dict = {"source_url": src["source_url"],
                    "collection_method": src["collection_method"],
                    "extra": extra or {}, "issuer": ""}
        logger.info("扫描来源[%s] %s", src["source_key"] or sid, src["column_name"])
        crawler = get_crawler(src_dict)
        items = crawler.scan(max_pages=max_pages or settings.MAX_PAGES_PER_RUN)

        # 来源异常检测（P2-6）：0条 / 骤降
        anomaly = self._detect_source_anomaly(sid, len(items))
        if anomaly:
            self.conn.execute("UPDATE sources SET anomaly_note=? WHERE source_id=?",
                              (anomaly, sid))

        stats = {"found": len(items), "new": 0, "cand": 0, "incl": 0, "excl": 0,
                 "fail": 0, "reason": anomaly or ""}
        for it in items:
            ex = self.conn.execute(
                "SELECT item_id FROM discovered_items WHERE source_id=? AND url=?",
                (sid, it.url)).fetchone()
            if ex:
                # 第十轮一：重复URL仍进入元数据补全流程（不再直接continue）
                try:
                    self._refresh_existing_metadata(src, it, batch_id)
                    self._meta_refresh_count(batch_id, "succeeded")
                except Exception as e:
                    logger.warning("元数据补全失败 %s: %s", it.url[:60], e)
                    self._meta_refresh_count(batch_id, "failed", str(e)[:150])
                continue
            stats["new"] += 1
            try:
                self._screen_item(src, it, batch_id, stats, fetch, classify)
            except sqlite3.IntegrityError:
                continue
        self.conn.execute("UPDATE sources SET last_checked_at=? WHERE source_id=?",
                          (now_iso(), sid))
        if items:
            self.conn.execute("UPDATE sources SET last_success_at=? WHERE source_id=?",
                              (now_iso(), sid))
        self._log_batch(batch_id, sid, stats, anomaly=anomaly)
        self.conn.commit()
        return not anomaly

    def _detect_source_anomaly(self, source_id: int, n_items: int) -> str:
        if n_items == 0:
            return "扫描返回0条：疑似栏目改版/selector失效，需人工检查"
        rows = [r[0] for r in self.conn.execute(
            "SELECT items_found FROM crawl_logs WHERE source_id=? AND items_found>0 "
            "ORDER BY log_id DESC LIMIT 5", (source_id,)).fetchall()]
        if len(rows) >= 3:
            med = sorted(rows)[len(rows) // 2]
            if med > 10 and n_items < med * DROP_RATIO_ALERT:
                return f"条目数骤降({n_items} vs 近期中位{med})，疑似结构变化"
        return ""

    def _screen_item(self, src, item, batch_id: int, stats: dict,
                     fetch: bool, classify: bool):
        sid = src["source_id"]
        sr = self.screener.screen(item.title, item.summary, src["source_type"])
        if sr.result == "excluded":
            self._record_discovery(sid, batch_id, item, "excluded", sr.reason, None,
                                   process_state="done")
            stats["excl"] += 1
            return
        stats["cand"] += 1
        # 新候选 => fetch_pending 政策记录（初筛结果存档，处理状态机接管）
        policy_id = self._insert_or_merge_policy(src, item, sr, batch_id)
        self._record_discovery(sid, batch_id, item, sr.result, sr.reason, policy_id,
                               process_state="fetch_pending" if policy_id else "done")
        # 命中去重合并（policy_id指向既有主体）时不重复统计候选处理

    # ================= 入库与去重 =================
    def _insert_or_merge_policy(self, src, item, sr, batch_id: int) -> int | None:
        """新发现候选：先查重；同一政策跨来源 => 合并进既有主体返回其ID。"""
        dup = find_duplicate(self.conn, url=item.url, title=item.title,
                             region_id=src["region_id"], doc_number=item.doc_number or "",
                             issuers=[item.issuer] if item.issuer else [],
                             content_hash="")
        if dup:
            if dup.conflict:
                # 层5/冲突：作为新主体进入review_pending（不自动合并）
                pid = self._insert_policy(src, item, sr, status="review_pending")
                self.conn.execute(
                    "UPDATE policies SET last_error=? WHERE policy_id=?",
                    (f"疑似与policy#{dup.policy_id}重复({dup.how})，待人工确认", pid))
                self.conn.commit()
                return pid
            merge_source_into_policy(self.conn, dup.policy_id, src["source_id"],
                                     item.url, now_iso())
            self._link_discovered_url(src["source_id"], item.url, dup.policy_id)
            self.conn.commit()
            return dup.policy_id
        return self._insert_policy(src, item, sr, status="fetch_pending")

    def _insert_policy(self, src, item, sr, status: str) -> int:
        region = self.conn.execute(
            "SELECT administrative_level FROM regions WHERE region_id=?",
            (src["region_id"],)).fetchone()
        tn = settings.normalize_title(item.title)
        cur = self.conn.execute(
            """INSERT INTO policies(title, document_number, region_id, administrative_level,
               published_at, canonical_url, title_norm, full_text, classification_reason,
               processing_status, first_seen_at, last_checked_at, created_at, updated_at,
               official_summary)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (item.title, item.doc_number or None, src["region_id"],
             region["administrative_level"] if region else "unknown",
             item.published_at or None, item.url, tn, "", sr.reason,
             status, now_iso(), now_iso(), now_iso(), now_iso(),
             (item.summary or "")[:2000] or None))
        pid = cur.lastrowid
        self.conn.execute(
            "INSERT OR IGNORE INTO policy_sources(policy_id, source_id, discovered_url, "
            "discovered_at, is_canonical) VALUES(?,?,?,?,1)",
            (pid, src["source_id"], item.url, now_iso()))
        return pid

    def _link_discovered_url(self, source_id: int, url: str, policy_id: int):
        self.conn.execute(
            "UPDATE discovered_items SET policy_id=?, process_state='linked' "
            "WHERE source_id=? AND url=?", (policy_id, source_id, url))

    def _record_discovery(self, sid, batch_id, item, result, reason, policy_id,
                          process_state=None):
        """新发现写入。"""
        self.conn.execute(
            """INSERT INTO discovered_items(source_id, batch_id, title, url, published_at,
               screen_result, screen_reason, policy_id, discovered_at, process_state,
               issuer, last_seen_batch_id, last_seen_at, seen_count)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
            (sid, batch_id, item.title, item.url, item.published_at or None,
             result, reason, policy_id, now_iso(), process_state,
             (item.issuer or "")[:100] or None, batch_id, now_iso()))
        self.conn.commit()

    def _refresh_existing_metadata(self, src_row, item, batch_id):
        """第十轮一：重复URL的独立元数据补全流程。

        四情况（published_at/issuer/title一致规则）：
        旧空+新非空→补全；旧非空+新空→保留；两非空不同→conflict表不覆盖；相同→不动。
        冲突写metadata_conflicts；计数写batch_metrics；联动补policies空字段。
        """
        sid = src_row["source_id"]
        old = self.conn.execute(
            "SELECT item_id, title, published_at, issuer, policy_id "
            "FROM discovered_items WHERE source_id=? AND url=?",
            (sid, item.url)).fetchone()
        if not old:
            return
        m = {"published_at_filled": 0, "issuer_filled": 0, "title_filled": 0,
             "conflict_count": 0}
        new_date = item.published_at or None
        new_issuer = ((item.issuer or "")[:100] or None)
        new_title = (item.title or "").strip() or None

        def apply(field, old_val, new_val):
            """返回(最终值, action) action: keep/fill/same/conflict。"""
            if old_val is None or old_val == "":
                if new_val:
                    m[field.replace("_at", "_at").replace("_filled", "_filled")] = \
                        m.get(field.replace("_at", "_at").replace("_filled", "_filled"), 0)
                    return new_val, "fill"
                return old_val, "keep"
            if new_val is None or new_val == "":
                return old_val, "keep"
            if re.sub(r"\s+", "", str(old_val)) == re.sub(r"\s+", "", str(new_val)):
                return old_val, "same"
            return old_val, "conflict"

        date_v, date_a = apply("published_at_filled", old["published_at"], new_date)
        iss_v, iss_a = apply("issuer_filled", old["issuer"], new_issuer)
        tit_v, tit_a = apply("title_filled", old["title"], new_title)
        if date_a == "fill":
            m["published_at_filled"] = 1
        if iss_a == "fill":
            m["issuer_filled"] = 1
        if tit_a == "fill":
            m["title_filled"] = 1
        # 冲突记录
        def _norm(v):
            return re.sub(r"\s+", "", str(v or ""))
        for field, ov, nv in [("published_at", old["published_at"], new_date),
                              ("issuer", old["issuer"], new_issuer),
                              ("title", old["title"], new_title)]:
            if ov and nv and _norm(ov) != _norm(nv):
                dup_conf = self.conn.execute(
                    """SELECT 1 FROM metadata_conflicts WHERE discovered_item_id=?
                       AND field_name=? AND old_value=? AND new_value=? LIMIT 1""",
                    (old["item_id"], field, str(ov)[:300], str(nv)[:300])).fetchone()
                if not dup_conf:   # 第十一轮二：相同冲突只留一条
                    m["conflict_count"] += 1
                    self.conn.execute(
                        """INSERT INTO metadata_conflicts(source_id, discovered_item_id,
                           url, field_name, old_value, new_value, batch_id, detected_at)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (sid, old["item_id"], item.url, field,
                         str(ov)[:300], str(nv)[:300], batch_id, now_iso()))
        # 更新discovered（第十一轮一：首次batch_id永不覆盖；只更新last_seen与元数据填空）
        self.conn.execute(
            """UPDATE discovered_items SET last_seen_batch_id=?, last_seen_at=?,
               seen_count=seen_count+1, published_at=?, issuer=?, title=?
               WHERE source_id=? AND url=?""",
            (batch_id, now_iso(), date_v, iss_v, tit_v, sid, item.url))
        # 联动补policies空字段（第十轮一.4）
        pid = old["policy_id"]
        if pid:
            pold = self.conn.execute(
                "SELECT published_at, issuer_names FROM policies WHERE policy_id=?",
                (pid,)).fetchone()
            if pold:
                if (pold["published_at"] is None) and date_v:
                    self.conn.execute(
                        "UPDATE policies SET published_at=? WHERE policy_id=?",
                        (date_v, pid))
                if (not pold["issuer_names"] or pold["issuer_names"] in ("", "[]")) and iss_v:
                    self.conn.execute(
                        "UPDATE policies SET issuer_names=? WHERE policy_id=?",
                        (json.dumps([iss_v], ensure_ascii=False), pid))
        # 批次统计落库（batch_metrics表，第十轮二）
        self._record_batch_metrics(batch_id, m)
        self.conn.commit()

    def _meta_refresh_count(self, batch_id, outcome, reason=""):
        """第十一轮九：refresh尝试/成功/失败计数入batch_metrics。"""
        col = {"succeeded": "metadata_refresh_succeeded",
               "failed": "metadata_refresh_failed"}[outcome]
        ex = self.conn.execute(
            "SELECT 1 FROM batch_metrics WHERE batch_id=?", (batch_id,)).fetchone()
        if ex:
            self.conn.execute(
                "UPDATE batch_metrics SET metadata_refresh_attempted=metadata_refresh_attempted+1, "
                + col + "=" + col + "+1 WHERE batch_id=?", (batch_id,))
        else:
            self.conn.execute(
                "INSERT INTO batch_metrics(batch_id, metadata_refresh_attempted, " + col + ") "
                "VALUES(?, 1, 1)", (batch_id,))
        self.conn.commit()

    def _record_batch_metrics(self, batch_id, delta):
        """第十轮二：补全统计写入batch_metrics（累积）。"""
        row = self.conn.execute(
            "SELECT published_at_filled, issuer_filled, title_filled, conflict_count "
            "FROM batch_metrics WHERE batch_id=?", (batch_id,)).fetchone()
        if row:
            self.conn.execute(
                """UPDATE batch_metrics SET published_at_filled=?,
                   issuer_filled=?, title_filled=?, conflict_count=? WHERE batch_id=?""",
                (row["published_at_filled"] + delta.get("published_at_filled", 0),
                 row["issuer_filled"] + delta.get("issuer_filled", 0),
                 row["title_filled"] + delta.get("title_filled", 0),
                 row["conflict_count"] + delta.get("conflict_count", 0), batch_id))
        else:
            self.conn.execute(
                """INSERT INTO batch_metrics(batch_id, published_at_filled,
                   issuer_filled, title_filled, conflict_count)
                   VALUES(?,?,?,?,?)""",
                (batch_id, delta.get("published_at_filled", 0),
                 delta.get("issuer_filled", 0),
                 delta.get("title_filled", 0),
                 delta.get("conflict_count", 0)))


    # ================= 续跑与抓取 =================
    def _resume_pending(self, fetch: bool, classify: bool) -> dict:
        stats = {"extracted": 0, "classified": 0, "failed": 0, "dead": 0,
                 "pending_class": 0, "review": 0, "duplicate_merged": 0, "included": 0}
        if fetch:
            rows = self.conn.execute(
                """SELECT p.policy_id FROM policies p
                   JOIN discovered_items d ON d.policy_id = p.policy_id
                     AND d.url = p.canonical_url
                   WHERE p.processing_status IN ('fetch_pending','extract_failed_retryable')
                     AND (p.next_retry_at IS NULL OR p.next_retry_at <= ?)
                   ORDER BY p.policy_id LIMIT 200""", (now_iso(),)).fetchall()
            for r in rows:
                self._fetch_and_store(r["policy_id"])
                after = self.conn.execute(
                    "SELECT processing_status FROM policies WHERE policy_id=?",
                    (r["policy_id"],)).fetchone()[0]
                if after == "review_pending":
                    stats["extracted"] += 1; stats["review"] += 1
                elif after == "fetched":
                    stats["extracted"] += 1
                elif after == "duplicate_merged":
                    stats["duplicate_merged"] += 1
                elif after == "dead_letter":
                    stats["dead"] += 1
                else:
                    stats["failed"] += 1
        if classify:
            rows = self.conn.execute(
                "SELECT policy_id FROM policies WHERE processing_status IN "
                "('fetched','classification_pending','classification_failed_retryable')"
                ).fetchall()
            self._classify_queue()
            for r in rows:
                after = self.conn.execute(
                    "SELECT processing_status FROM policies WHERE policy_id=?",
                    (r["policy_id"],)).fetchone()[0]
                if after == "included":
                    stats["classified"] += 1; stats["included"] += 1
                elif after == "review_pending":
                    stats["review"] += 1
                elif after == "classification_pending":
                    stats["pending_class"] += 1
                elif after in ("classification_failed_retryable",):
                    stats["failed"] += 1
        return stats

    def _log_batch_summary(self, batch_id: int, stats: dict):
        n_included = int(stats.get("included", 0) or 0)
        n_failed = int((stats.get("failed", 0) or 0) + (stats.get("dead", 0) or 0))
        note = ("续跑阶段统计: extracted={0} included={1} pending_class={2} "
                "review={3} merged={4} failed={5}".format(
                    stats.get("extracted", 0), n_included,
                    stats.get("pending_class", 0), stats.get("review", 0),
                    stats.get("duplicate_merged", 0), n_failed))
        anomaly = ("{0}个提取/分类失败任务".format(n_failed)) if n_failed else ""
        self.conn.execute(
            "INSERT INTO crawl_logs(batch_id, source_id, run_at, items_found, "
            "items_new, candidates, included, excluded, failed, failure_reason, anomaly) "
            "VALUES(?,?,?,0,0,0,?,0,?,?,?)",
            (batch_id, None, now_iso(), n_included, n_failed, note, anomaly))
        self.conn.commit()

    def _advance_failure(self, policy_id: int, stage: str, reason: str):
        try:
            self.conn.execute("BEGIN")
            self._advance_failure_tx(policy_id, stage, reason)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")

    def _advance_failure_tx(self, policy_id: int, stage: str, reason: str):
        # 对抗审查P3-18：退避按"本次之后的总次数"计算（旧值+1），
        # 修复此前读旧值导致指数偏短1档的问题
        if stage == "extract":
            max_att = settings.FETCH_MAX_ATTEMPTS
            self.conn.execute(
                """UPDATE policies SET attempt_count=attempt_count+1,
                   last_attempt_at=?, last_error=?, next_retry_at=?,
                   processing_status=CASE WHEN attempt_count+1 >= ?
                     THEN 'dead_letter' ELSE 'extract_failed_retryable' END,
                   updated_at=? WHERE policy_id=?""",
                (now_iso(), reason[:300],
                 now_iso_plus_seconds(settings.RETRY_BACKOFF_BASE *
                                      (2 ** min(5, self._attempts(policy_id, "extract") + 1))),
                 max_att, now_iso(), policy_id))
        else:
            n = self._attempts(policy_id, "classify") + 1
            self.conn.execute(
                """UPDATE policies SET classification_attempts=classification_attempts+1,
                   last_attempt_at=?, last_error=?, next_retry_at=?,
                   processing_status=CASE WHEN classification_attempts+1 >= ?
                     THEN 'review_pending' ELSE 'classification_failed_retryable' END,
                   updated_at=? WHERE policy_id=?""",
                (now_iso(), reason[:300],
                 now_iso_plus_seconds(settings.RETRY_BACKOFF_BASE * (2 ** min(5, n))),
                 settings.LLM_MAX_ATTEMPTS * 2, now_iso(), policy_id))

    def _attempts(self, policy_id: int, stage: str) -> int:
        col = "attempt_count" if stage == "extract" else "classification_attempts"
        r = self.conn.execute("SELECT " + col + " v FROM policies WHERE policy_id=?",
                              (policy_id,)).fetchone()
        return r["v"] if r and r["v"] else 0

    def _classify_queue(self, limit: int = 200):
        rows = self.conn.execute(
            """SELECT policy_id, title, full_text FROM policies
               WHERE processing_status IN ('fetched','classification_pending',
                    'classification_failed_retryable')
                 AND (classification_status IS NULL OR classification_status IN
                      ('pending','validation_failed'))
                 AND (next_retry_at IS NULL OR next_retry_at <= ? OR
                      processing_status='fetched')
               ORDER BY policy_id LIMIT ?""", (now_iso(), limit)).fetchall()
        if not self.classifier.enabled:
            filtered = []
            for r in rows:
                prior = self.conn.execute(
                    "SELECT classification_json FROM policies WHERE policy_id=?",
                    (r["policy_id"],)).fetchone()
                h = self.conn.execute(
                    "SELECT COUNT(*) FROM classification_history WHERE policy_id=? "
                    "AND classification_mode='rule_test'", (r["policy_id"],)).fetchone()
                if not (h[0] > 0 and prior and prior[0]
                       and "rule_test参考" in (prior[0] or "")):
                    filtered.append(r)
            rows = filtered
        for r in rows:
            self._classify_policy(r["policy_id"], r["title"], r["full_text"] or "")

    def _classify_policy(self, pid: int, title: str, full_text: str):
        src_row = self.conn.execute(
            "SELECT s.column_name FROM policy_sources ps JOIN sources s "
            "USING(source_id) WHERE ps.policy_id=? AND ps.is_canonical=1 LIMIT 1",
            (pid,)).fetchone()
        out = self.classifier.classify(
            title, full_text,
            {"source_column": src_row["column_name"] if src_row else ""})
        self._apply_classification(pid, out)

    def _apply_classification(self, pid: int, out: dict):
        mode = out.get("mode", "rule_test")
        status = out.get("status", "pending")
        version = "{0}/{1}".format(self.classifier.prompt_version, self.classifier.model)
        try:
            self.conn.execute("BEGIN")
            self.conn.execute(
                """INSERT INTO classification_history(policy_id, classification_mode,
                   model, prompt_version, rule_version, executed_at, raw_output,
                   validated, error, prompt_tokens, completion_tokens, cache_key)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, mode, self.classifier.model if mode == "llm" else None,
                 self.classifier.prompt_version, self.classifier.rule_version, now_iso(),
                 (out.get("raw") or json.dumps(out.get("result") or {},
                                               ensure_ascii=False))[:20000],
                 1 if status == "classified" else 0, out.get("error"),
                 (out.get("usage") or {}).get("prompt_tokens"),
                 (out.get("usage") or {}).get("completion_tokens"),
                 out.get("cache_key")))
            if status == "pending":
                existing = self.conn.execute(
                    "SELECT classification_mode, classification_status FROM policies "
                    "WHERE policy_id=?", (pid,)).fetchone()
                already = (existing and existing["classification_mode"] in ("llm", "human")
                           and existing["classification_status"] == "classified")
                result = out.get("result") or {}
                if not already:
                    self.conn.execute(
                        """UPDATE policies SET
                           processing_status=CASE WHEN processing_status IN
                             ('fetched','classification_failed_retryable')
                             THEN 'classification_pending' ELSE processing_status END,
                           classification_mode=?, classification_status='pending',
                           review_status='pending', classification_version=?,
                           primary_domain=NULL, relevance=NULL, summary=NULL,
                           classification_json=?, updated_at=? WHERE policy_id=?""",
                        (mode, version,
                         json.dumps({"rule_test_domains": result.get("domains", []),
                                     "note": "rule_test参考，非正式分类"},
                                    ensure_ascii=False), now_iso(), pid))
                self.conn.execute("COMMIT")
                return
            if status == "validation_failed":
                self.conn.execute(
                    "UPDATE policies SET relevance=NULL, primary_domain=NULL, "
                    "summary=NULL WHERE policy_id=? AND classification_mode='llm'",
                    (pid,))
                n = self._attempts(pid, "classify")
                att = n + 1
                new_status = ("review_pending" if att >= settings.LLM_MAX_ATTEMPTS * 2
                              else "classification_failed_retryable")
                self.conn.execute(
                    """UPDATE policies SET processing_status=?, classification_status=
                       'validation_failed', classification_mode='llm',
                       classification_attempts=?, last_attempt_at=?, last_error=?,
                       next_retry_at=?, review_status='pending', updated_at=?
                       WHERE policy_id=?""",
                    (new_status, att, now_iso(), (out.get("error") or "")[:300],
                     now_iso_plus_seconds(settings.RETRY_BACKOFF_BASE *
                                          (2 ** min(5, n))), now_iso(), pid))
                self.conn.execute("COMMIT")
                return
            result = out["result"]
            comp_row = self.conn.execute(
                "SELECT content_completeness FROM policies WHERE policy_id=?",
                (pid,)).fetchone()
            completeness = (comp_row["content_completeness"] if comp_row else None)
            if completeness != "complete":
                self.conn.execute(
                    """UPDATE policies SET processing_status='review_pending',
                       review_status='pending', classification_json=?,
                       classification_mode='llm', classification_version=?,
                       last_error=COALESCE(last_error,'') ||
                       '；正文不完整(' || COALESCE(?, 'unknown') || ')，LLM结果待人工确认',
                       updated_at=? WHERE policy_id=?""",
                    (json.dumps(result, ensure_ascii=False), version, completeness,
                     now_iso(), pid))
                self.conn.execute(
                    "INSERT INTO classification_history(policy_id, classification_mode, "
                    "model, prompt_version, rule_version, executed_at, raw_output, "
                    "validated, error) VALUES(?,?,?,?,?,?,?,?,?)",
                    (pid, "llm", self.classifier.model, self.classifier.prompt_version,
                     self.classifier.rule_version, now_iso(),
                     json.dumps(result, ensure_ascii=False)[:20000], 1,
                     "held_for_review: completeness=" + str(completeness)))
                self.conn.execute("COMMIT")
                return
            if result["primary_domain"] == "99":
                concrete = [d for d in result["domains"]
                            if d in ("01", "02", "03", "04", "05")]
                if len(set(concrete)) < 2:
                    result = dict(result, needs_review=True)
            if not result["is_policy"] or result["relevance"] == "C":
                self._clear_relations(pid)
                self.conn.execute(
                    """UPDATE policies SET processing_status='excluded', relevance=NULL,
                       primary_domain=NULL, summary=?, classification_reason=?,
                       classification_json=?, classification_mode='llm',
                       classification_status='classified', classification_version=?,
                       needs_review=?, review_status=NULL, updated_at=?
                       WHERE policy_id=?""",
                    (result["summary"], result["reason"],
                     json.dumps(result, ensure_ascii=False), version,
                     1 if result["needs_review"] else 0, now_iso(), pid))
                self.conn.execute("COMMIT")
                return
            self._clear_relations(pid)
            for dom in result["domains"]:
                if dom in ("01", "02", "03", "04", "05"):
                    self.conn.execute(
                        "INSERT OR IGNORE INTO policy_domains(policy_id, domain_id, "
                        "is_primary) VALUES(?,?,?)",
                        (pid, dom, 1 if dom == result["primary_domain"] else 0))
            for tag in result["tags"]:
                self.conn.execute("INSERT OR IGNORE INTO tags(tag_name) VALUES(?)", (tag,))
                tid = self.conn.execute("SELECT tag_id FROM tags WHERE tag_name=?",
                                        (tag,)).fetchone()[0]
                self.conn.execute("INSERT OR IGNORE INTO policy_tags(policy_id, tag_id) "
                                  "VALUES(?,?)", (pid, tid))
            review = "pending" if result["needs_review"] else None
            self.conn.execute(
                """UPDATE policies SET processing_status='included', relevance=?,
                   primary_domain=?, summary=?, classification_reason=?,
                   classification_json=?, classification_mode='llm',
                   classification_status='classified', classification_version=?,
                   needs_review=?, review_status=?, next_retry_at=NULL,
                   last_error=NULL, classification_attempts=0, updated_at=?
                   WHERE policy_id=?""",
                (result["relevance"], result["primary_domain"], result["summary"],
                 result["reason"], json.dumps(result, ensure_ascii=False), version,
                 1 if result["needs_review"] else 0, review, now_iso(), pid))
            self.conn.execute(
                "UPDATE discovered_items SET process_state='done' WHERE policy_id=?",
                (pid,))
            self.conn.execute("COMMIT")
        except Exception as e:
            try:
                self.conn.execute("ROLLBACK")
            except Exception:
                pass
            logger.exception("分类事务失败 policy=%s: %s", pid, e)

    def _clear_relations(self, pid: int):
        self.conn.execute("DELETE FROM policy_domains WHERE policy_id=?", (pid,))
        self.conn.execute("DELETE FROM policy_tags WHERE policy_id=?", (pid,))

    # ================= 正文抓取（v9等价+第十轮保留completeness） =================
    def _fetch_and_store(self, policy_id: int):
        p = self.conn.execute(
            "SELECT * FROM policies WHERE policy_id=?", (policy_id,)).fetchone()
        if not p:
            return
        d = self.conn.execute(
            "SELECT source_id FROM policy_sources WHERE policy_id=? AND is_canonical=1 "
            "LIMIT 1", (policy_id,)).fetchone()
        src = self.conn.execute("SELECT * FROM sources WHERE source_id=?",
                                (d["source_id"],)).fetchone() if d else None
        url = p["canonical_url"]
        # 第十轮七：gov.cn等政府站HTTP旧链升级HTTPS（#259案例）
        if url and url.startswith("http://") and ".gov.cn" in url:
            url_https = "https://" + url[len("http://"):]
        else:
            url_https = None
        issuer_saved = self.conn.execute(     "SELECT issuer FROM discovered_items WHERE policy_id=? AND url=?",
            (policy_id, url)).fetchone()
        issuer_in = issuer_saved["issuer"] if issuer_saved and issuer_saved["issuer"] else ""
        item_like = type("I", (), {"url": url, "title": p["title"],
                                   "summary": p["official_summary"] or "",
                                   "doc_number": p["document_number"] or "",
                                   "issuer": issuer_in,
                                   "published_at": p["published_at"] or "",
                                   "extra": {}})()
        try:
            doc = self._extract_with_api(src, item_like) if src else extract_by_url(url)
        except Exception as e:
            self._advance_failure(policy_id, "extract",
                                  "{0}: {1}".format(type(e).__name__, e))
            return
        full_text = doc.text
        attach_fail = 0
        attach_needs_ocr = 0
        for i, att in enumerate(doc.attachments[:MAX_ATTACH_COUNT]):
            rec = extract_attachment(att, referer=url, index=i + 1)
            doc.files.append(rec)
            if rec.extracted_ok:
                full_text += "\n\n【附件：" + att["title"] + "】\n" + rec.text[:50000]
            elif rec.needs_ocr:
                attach_needs_ocr += 1
            else:
                attach_fail += 1
        unprocessed = [{"url": att["url"], "title": att.get("title", ""),
                        "reason": "超过单政策附件处理上限"}
                       for att in doc.attachments[MAX_ATTACH_COUNT:]]
        chash = content_fingerprint(full_text)
        dup = find_duplicate(self.conn, url="", title=p["title"],
                             region_id=p["region_id"],
                             doc_number=self._docnum_from_text(full_text, p),
                             issuers=[issuer_in] if issuer_in else [],
                             content_hash=chash)
        meta = parse_policy_metadata(p["title"], full_text,
                                     api_issuer=issuer_in or None)
        main_ok = doc.extracted_ok and (not doc.files or any(
            f.role == "main" and f.extracted_ok for f in doc.files))
        main_rec = next((f for f in doc.files if f.role == "main"), None)
        needs_ocr_any = (main_rec is not None and main_rec.needs_ocr) or attach_needs_ocr > 0
        text_truncated = len(full_text) >= 199999
        n_nonspace = len(re.sub(r"\s+", "", doc.text or ""))
        shell_like = (n_nonspace < 600 and not doc.attachments and
                      (n_nonspace == 0 or bool(re.search(
                          r"现将|印发给你们|发文机关|发文字号|成文日期", doc.text or ""))))
        if not main_ok and doc.attachments:
            completeness = "attachment_failed"
        elif shell_like:
            completeness = "incomplete"
            main_ok = False
        elif not main_ok:
            completeness = "partial"
        elif needs_ocr_any:
            completeness = "needs_ocr"
        elif text_truncated:
            completeness = "text_truncated"
        elif doc.attachments and attach_fail > 0:
            completeness = "attachment_failed"
        else:
            completeness = "complete"
        quality = doc.quality_score or max(
            [f.quality_score for f in doc.files], default=0.0)
        # 第十一轮四：HTTP成功但正文不合格（短/壳/质量差）→尝试HTTPS重试
        if (not main_ok and url.startswith("http://") and ".gov.cn" in url):
            url_https = "https://" + url[len("http://"):]
            try:
                src2 = self.conn.execute(
                    "SELECT s.* FROM policy_sources ps JOIN sources s USING(source_id) "
                    "WHERE ps.policy_id=? AND ps.is_canonical=1 LIMIT 1",
                    (policy_id,)).fetchone()
                item2 = type("I2", (), {"url": url_https, "title": p["title"],
                                         "summary": "", "doc_number": "", "issuer": "",
                                         "published_at": "", "extra": {}})()
                doc2 = self._extract_with_api(src2, item2) if src2 else extract_by_url(url_https)
                main2_ok = doc2.extracted_ok and (not doc2.files or any(
                    f.role == "main" and f.extracted_ok for f in doc2.files))
                if main2_ok and len(re.sub(r"\s+", "", doc2.text or "")) > len(
                        re.sub(r"\s+", "", doc.text or "")):
                    doc = doc2
                    main_ok = True
                    # 回退成功后重算完整性与质量（第十一轮四）
                    n_nonspace2 = len(re.sub(r"\s+", "", doc.text or ""))
                    shell_like2 = (n_nonspace2 < 600 and not doc.attachments and
                                   bool(re.search(r"现将|印发给你们|发文机关|发文字号",
                                                  doc.text or "")))
                    if not main_ok:
                        completeness = "partial"
                    elif shell_like2:
                        completeness = "incomplete"
                    elif doc.attachments and attach_fail > 0:
                        completeness = "attachment_failed"
                    else:
                        completeness = "complete"
                    quality = doc.quality_score or 0.0
                    full_text = doc.text          # 回退成功后同步正文变量
                    chash = content_fingerprint(full_text)
                    logger.info("HTTPS回退成功 %s", url_https[:70])
            except Exception as e:
                logger.info("HTTPS回退失败(保留HTTP证据) %s: %s", url_https[:60], e)

        try:
            self.conn.execute("BEGIN")
            self._write_raw_files(policy_id, doc)
            if dup and not dup.conflict and dup.policy_id != policy_id:
                # src为None（续跑队列无canonical来源）时source_id=0会触发
                # policy_sources外键违规、整个事务回滚 → 表现为该政策永久
                # 提取失败（对抗审查P3-13）。改为：能回查到来源就补关联，
                # 查不到则只做合并记账、跳过来源关联。
                src_id = src["source_id"] if src else None
                if src_id is None:
                    srow = self.conn.execute(
                        "SELECT source_id FROM policy_sources WHERE policy_id=? "
                        "AND is_canonical=1 LIMIT 1", (policy_id,)).fetchone()
                    if srow:
                        src_id = srow["source_id"]
                    else:
                        drow = self.conn.execute(
                            "SELECT source_id FROM discovered_items WHERE policy_id=? "
                            "LIMIT 1", (policy_id,)).fetchone()
                        src_id = drow["source_id"] if drow else None
                if src_id is not None:
                    merge_source_into_policy(self.conn, dup.policy_id, src_id,
                                             url, now_iso())
                self.conn.execute(
                    "UPDATE policies SET content_hash=?, processing_status="
                    "'duplicate_merged', source_of_duplicate=?, last_error=NULL, "
                    "updated_at=? WHERE policy_id=?",
                    (chash, dup.policy_id, now_iso(), policy_id))
                self.conn.execute(
                    "UPDATE discovered_items SET policy_id=?, process_state='linked' "
                    "WHERE policy_id=?", (dup.policy_id, policy_id))
                self.conn.execute(
                    "UPDATE discovered_items SET process_state='done' WHERE policy_id=?",
                    (dup.policy_id,))
            elif not main_ok:
                p_row = self.conn.execute(
                    "SELECT official_summary FROM policies WHERE policy_id=?",
                    (policy_id,)).fetchone()
                osum = (p_row["official_summary"] or "") if p_row else ""
                if completeness == "incomplete":
                    self.conn.execute(
                        """UPDATE policies SET content_completeness='incomplete',
                           processing_status='review_pending', review_status='pending',
                           last_error='仅通知外壳/元数据页，实质内容未获取——需人工',
                           fetch_attempts=fetch_attempts+1, last_attempt_at=?,
                           classification_status='pending', updated_at=?
                           WHERE policy_id=?""",
                        (now_iso(), now_iso(), policy_id))
                elif len(re.sub(r"\s+", "", osum)) >= 80:
                    self.conn.execute(
                        """UPDATE policies SET full_text=?, content_quality=0.3,
                           content_completeness='summary_only',
                           processing_status='review_pending', review_status='pending',
                           last_error='正文JS渲染不可得，仅官方摘要——必须人工核验',
                           fetch_attempts=fetch_attempts+1, last_attempt_at=?,
                           classification_status='pending', updated_at=?
                           WHERE policy_id=?""",
                        (osum, now_iso(), now_iso(), policy_id))
                else:
                    self._advance_failure_tx(policy_id, "extract",
                                             doc.fail_reason or "正文质量不合格")
            else:
                final_status = ("fetched" if completeness == "complete"
                                else "review_pending")
                self.conn.execute(
                    """UPDATE policies SET full_text=?, content_hash=?, content_quality=?,
                       content_completeness=?, document_number=COALESCE(?, document_number),
                       issuer_names=COALESCE(?, issuer_names), unprocessed_attachments=?,
                       published_at=COALESCE(published_at, ?), processing_status=?,
                       last_error=?, fetch_attempts=fetch_attempts+1,
                       last_attempt_at=?, classification_status='pending',
                       review_status=CASE WHEN ?='review_pending' THEN 'pending'
                           ELSE review_status END, updated_at=?
                       WHERE policy_id=?""",
                    (full_text[:200000], chash, quality, completeness,
                     meta.doc_number or None,
                     json.dumps(meta.issuers, ensure_ascii=False) if meta.issuers else None,
                     json.dumps(unprocessed, ensure_ascii=False) if unprocessed else None,
                     meta.published_at or None, final_status,
                     None if completeness == "complete" else
                     "正文完整性=" + completeness + "，需人工核验后处理",
                     now_iso(), final_status, now_iso(), policy_id))
                if final_status == "review_pending":
                    self.conn.execute(
                        "UPDATE policies SET needs_review=1 WHERE policy_id=?",
                        (policy_id,))
                self._write_departments(policy_id, meta.issuers or
                                        ([issuer_in] if issuer_in else []))
            cur_st = self.conn.execute(
                "SELECT processing_status FROM policies WHERE policy_id=?",
                (policy_id,)).fetchone()
            if cur_st:
                st = cur_st[0]
                d_state = ("done" if st in ("fetched", "classification_pending",
                                            "included", "excluded", "duplicate_merged")
                           else "processing")
                self.conn.execute(
                    "UPDATE discovered_items SET process_state=? WHERE policy_id=? "
                    "AND process_state NOT IN ('done','linked')",
                    (d_state, policy_id))
            self.conn.execute("COMMIT")
        except Exception as e:
            self.conn.execute("ROLLBACK")
            logger.exception("fetch事务失败 policy=%s: %s", policy_id, e)
            self._advance_failure(policy_id, "extract", "事务失败: {0}".format(e))

    def _docnum_from_text(self, text: str, p) -> str:
        return p["document_number"] or parse_policy_metadata(p["title"], text).doc_number

    def _extract_with_api(self, src, item, policy_row=None):
        url = item.url
        from src.extractor import (ExtractedDoc, extract_by_url as _fallback,
                                   quality_pass, FileRecord, _save_snapshot,
                                   sha256_bytes)
        import re as _re2
        import requests as _rq

        def _api_doc(clob, attach_list, raw_payload):
            from bs4 import BeautifulSoup
            text = BeautifulSoup(clob, "lxml").get_text(chr(10), strip=True)
            doc = ExtractedDoc(url=url, text=text[:200000])
            ok, score, metrics, reason = quality_pass(text)
            doc.extracted_ok = ok
            doc.quality_score = score
            if not ok:
                doc.fail_reason = "API正文质量不合格: " + reason
            rec = FileRecord(role="main", url=url, real_type="api_json",
                             sha256=sha256_bytes(raw_payload),
                             file_size=len(raw_payload), text=text[:200000],
                             extracted_ok=ok, quality_score=score,
                             fail_reason=doc.fail_reason)
            try:
                rec.file_path = _save_snapshot(url + "#api", raw_payload)
            except Exception:
                pass
            doc.files = [rec]
            doc.attachments = attach_list[:5]
            doc.unprocessed_attachments = max(0, len(attach_list) - 5)
            doc.content_hash = content_fingerprint(text) if text else ""
            return doc

        m = _re2.search("nfra[.]gov[.]cn.*docId=([0-9]+)", url)
        if m:
            from src.crawlers.nfra_api import NfraApiCrawler
            import json as _json
            try:
                raw = _rq.get("https://www.nfra.gov.cn/cbircweb/DocInfo/SelectByDocId",
                              params={"docId": m.group(1)},
                              headers={"Referer": "https://www.nfra.gov.cn/cn/view/pages/ItemDetail.html",
                                       "User-Agent": "Mozilla/5.0"},
                              timeout=25, verify=settings.http_verify()).content
                detail = (_json.loads(raw) or {}).get("data") or {}
            except Exception:
                detail = NfraApiCrawler.fetch_detail(m.group(1)) or {}
                raw = _json.dumps(detail, ensure_ascii=False).encode("utf-8")
            clob = detail.get("docClob") or ""
            if clob:
                atts = []
                for att in (detail.get("attachmentInfoVOList") or []):
                    aurl = att.get("filePath") or att.get("attachUrl") or ""
                    if aurl:
                        if aurl.startswith("/"):
                            aurl = "https://www.nfra.gov.cn" + aurl
                        atts.append({"url": aurl,
                                     "title": att.get("attachName") or "附件",
                                     "type": aurl.rsplit(".", 1)[-1].lower()})
                return _api_doc(clob, atts, raw)
            return _fallback(url)
        m2 = _re2.search("shanghai[.]gov[.]cn/zhengce/detail/([0-9a-f-]+)", url)
        if m2:
            from src.crawlers.shanghai_api import ShanghaiApiCrawler
            detail, raw = {}, b""
            for sid2 in ("0113", "0001", "0002", "0003", "0101", "0201"):
                try:
                    resp = _rq.post("https://www.shanghai.gov.cn/gwk/policy/detail",
                                    json={"businessId": m2.group(1), "siteId": sid2},
                                    headers={"Content-Type": "application/json",
                                             "Referer": "https://www.shanghai.gov.cn/zhengce/list",
                                             "User-Agent": "Mozilla/5.0"},
                                    timeout=25, verify=settings.http_verify())
                    raw = resp.content
                    detail = (resp.json() or {}).get("data") or {}
                except Exception:
                    continue
                if detail.get("txt"):
                    break
            clob = detail.get("txt") or ""
            if clob:
                atts = []
                for att in (detail.get("attaches") or []):
                    pth = att.get("path") or ""
                    if pth:
                        if pth.startswith("/"):
                            pth = "https://www.shanghai.gov.cn" + pth
                        atts.append({"url": pth, "title": att.get("name") or "附件",
                                     "type": pth.rsplit(".", 1)[-1].lower()})
                return _api_doc(clob, atts, raw)
            return _fallback(url)
        return _fallback(url)

    def _write_raw_files(self, policy_id: int, doc):
        self.conn.execute("DELETE FROM raw_files WHERE policy_id=?", (policy_id,))
        for f in doc.files:
            row = f.raw_files_row()
            self.conn.execute(
                """INSERT INTO raw_files(policy_id, url, file_type, file_path, sha256,
                   extracted_ok, note, created_at, file_role, real_type, file_size,
                   extractor, quality_score, fail_reason, attach_index)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (policy_id, row["url"], row["real_type"], row["file_path"], row["sha256"],
                 row["extracted_ok"], json.dumps(f.extra, ensure_ascii=False)[:500],
                 now_iso(), row["file_role"], row["real_type"], row["file_size"],
                 row["extractor"], row["quality_score"], row["fail_reason"],
                 row["attach_index"]))

    def _write_departments(self, policy_id: int, issuers: list):
        if not issuers:
            return
        self.conn.execute("DELETE FROM policy_departments WHERE policy_id=?", (policy_id,))
        region_row = self.conn.execute(
            "SELECT region_id FROM policies WHERE policy_id=?", (policy_id,)).fetchone()
        region_id = region_row[0] if region_row else None
        for i, name in enumerate([n for n in issuers if n and len(n) >= 3][:8]):
            name = name.strip()
            row = self.conn.execute(
                "SELECT department_id FROM departments WHERE department_name=? "
                "OR aliases LIKE ? LIMIT 1",
                (name, "%" + name + "%")).fetchone()
            if not row:
                for v in [name, name.replace("办公厅", ""), name.replace("办公室", "")]:
                    if len(v) >= 3:
                        row = self.conn.execute(
                            "SELECT department_id FROM departments WHERE department_name=? "
                            "LIMIT 1", (v,)).fetchone()
                        if row:
                            break
            if not row:
                try:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO departments(department_name, region_id, "
                        "department_type, aliases) VALUES(?,?,?,?)",
                        (name, region_id, "auto_created",
                         json.dumps([name], ensure_ascii=False)))
                    row = self.conn.execute(
                        "SELECT department_id FROM departments WHERE department_name=? "
                        "AND department_type='auto_created' LIMIT 1", (name,)).fetchone()
                except Exception:
                    row = None
            if row:
                self.conn.execute(
                    "INSERT OR IGNORE INTO policy_departments(policy_id, department_id, "
                    "is_lead) VALUES(?,?,?)", (policy_id, row[0], 1 if i == 0 else 0))

    # ================= 人工审核 =================
    def review(self, policy_id: int, decision: str, reviewer: str = "human",
               note: str = "", overrides: dict = None) -> tuple:
        aliases = {"approve": "approved", "reject": "rejected",
                   "approved": "approved", "rejected": "rejected"}
        decision = aliases.get(decision)
        if not decision:
            raise ValueError("decision must be approved/rejected")
        p = self.conn.execute("SELECT * FROM policies WHERE policy_id=?",
                              (policy_id,)).fetchone()
        if not p:
            return False, ["政策不存在"]
        if decision == "rejected":
            try:
                self.conn.execute("BEGIN")
                self._clear_relations(policy_id)
                self.conn.execute(
                    """UPDATE policies SET processing_status='excluded',
                       review_status='rejected', relevance=NULL, primary_domain=NULL,
                       classification_reason=COALESCE(classification_reason,'') ||
                       '；人工驳回' || ?, updated_at=? WHERE policy_id=?""",
                    (("(" + note + ")") if note else "", now_iso(), policy_id))
                self.conn.execute(
                    "UPDATE discovered_items SET process_state='done' WHERE policy_id=?",
                    (policy_id,))
                self.conn.execute(
                    "INSERT INTO classification_history(policy_id, classification_mode, "
                    "executed_at, raw_output, validated, error) VALUES(?,?,?,?,1,?)",
                    (policy_id, "human", now_iso(),
                     json.dumps({"decision": "rejected", "note": note,
                                 "reviewer": reviewer}, ensure_ascii=False), None))
                self.conn.execute("COMMIT")
                return True, []
            except Exception as e:
                self.conn.execute("ROLLBACK")
                return False, ["驳回事务失败: {0}".format(e)]
        missing = []
        ov = overrides or {}
        relevance = ov.get("relevance") or p["relevance"]
        primary = ov.get("primary_domain") or p["primary_domain"]
        domains = ov.get("domains")
        summary = ov.get("summary") or p["summary"]
        evidence = ov.get("evidence")
        if evidence is None:
            try:
                evidence = json.loads(p["classification_json"] or "{}").get("evidence")
            except Exception:
                evidence = None
        completeness = p["content_completeness"]
        if completeness != "complete":
            missing.append("正文完整性({0}≠complete)".format(completeness or "unknown"))
        if relevance not in ("A", "B"):
            missing.append("A/B相关性")
        if not primary or primary not in ("01", "02", "03", "04", "05", "99"):
            missing.append("主领域")
        if not domains:
            domains = [r[0] for r in self.conn.execute(
                "SELECT domain_id FROM policy_domains WHERE policy_id=?",
                (policy_id,)).fetchall()]
        concrete = [d for d in (domains or []) if d in ("01", "02", "03", "04", "05")]
        if not concrete:
            missing.append("至少一个具体领域(01-05)")
        if primary == "99" and len(set(concrete)) < 2:
            missing.append("综合类需>=2具体领域")
        if not (summary or "").strip():
            missing.append("摘要")
        norm_text = re.sub(r"\s+", "", p["full_text"] or "")
        ev_ok = [str(ev) for ev in (evidence or [])
                 if re.sub(r"\s+", "", str(ev)) in norm_text]
        if not ev_ok:
            missing.append("可在原文定位的证据")
        if not reviewer or reviewer == "human":
            missing.append("实际审核人姓名(--reviewer)")
        if not (note or "").strip():
            missing.append("审核说明(--note)")
        if missing:
            return False, missing
        try:
            self.conn.execute("BEGIN")
            if ov and concrete and primary:
                self.conn.execute("DELETE FROM policy_domains WHERE policy_id=?",
                                  (policy_id,))
                for dm in set(concrete):
                    self.conn.execute(
                        "INSERT OR IGNORE INTO policy_domains(policy_id, domain_id, "
                        "is_primary) VALUES(?,?,?)",
                        (policy_id, dm, 1 if dm == primary else 0))
            for tag in (ov.get("tags") or []):
                self.conn.execute("INSERT OR IGNORE INTO tags(tag_name) VALUES(?)",
                                  (tag,))
                tid = self.conn.execute("SELECT tag_id FROM tags WHERE tag_name=?",
                                        (tag,)).fetchone()[0]
                self.conn.execute("INSERT OR IGNORE INTO policy_tags(policy_id, tag_id) "
                                  "VALUES(?,?)", (policy_id, tid))
            self.conn.execute(
                """UPDATE policies SET processing_status='included',
                   classification_mode='human', review_status='approved',
                   classification_status='classified', needs_review=0,
                   relevance=?, primary_domain=?, summary=?,
                   classification_version='human',
                   classification_reason=COALESCE(classification_reason,'') ||
                   '；人工批准(' || ? || ':' || ? || ')', updated_at=?
                   WHERE policy_id=?""",
                (relevance, primary, summary, reviewer, note, now_iso(), policy_id))
            self.conn.execute(
                "UPDATE discovered_items SET process_state='done' WHERE policy_id=?",
                (policy_id,))
            self.conn.execute(
                "INSERT INTO classification_history(policy_id, classification_mode, "
                "executed_at, raw_output, validated) VALUES(?,?,?,?,1)",
                (policy_id, "human", now_iso(),
                 json.dumps({"decision": "approved", "reviewer": reviewer, "note": note,
                             "relevance": relevance, "primary_domain": primary,
                             "domains": concrete, "evidence": ev_ok},
                            ensure_ascii=False)))
            self.conn.execute("COMMIT")
            return True, []
        except Exception as e:
            self.conn.execute("ROLLBACK")
            return False, ["批准事务失败: {0}".format(e)]

    # ================= 主数据同步（YAML权威+稳定键） =================
    def _load_sources(self, source_ids=None) -> list:
        if source_ids:
            marks = ",".join("?" * len(source_ids))
            return self.conn.execute(
                f"SELECT * FROM sources WHERE (source_id IN ({marks}) OR source_key IN ({marks})) "
                "AND enabled=1 ORDER BY source_id", [*source_ids, *source_ids]).fetchall()
        return self.conn.execute(
            "SELECT * FROM sources WHERE enabled=1 ORDER BY source_id").fetchall()

    def _log_batch(self, batch_id, source_id, stats=None, failure_reason="",
                   anomaly=""):
        if stats is None:
            stats = {}
        self.conn.execute(
            """INSERT INTO crawl_logs(batch_id, source_id, run_at, items_found, items_new,
               candidates, included, excluded, failed, failure_reason, anomaly)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (batch_id, source_id, now_iso(), stats.get("found", 0), stats.get("new", 0),
             stats.get("cand", 0), stats.get("incl", 0), stats.get("excl", 0),
             stats.get("fail", 0), failure_reason or stats.get("reason", ""), anomaly))

    def _ensure_master_data(self):
        regions = settings.load_regions()
        for r in regions["regions"]:
            self.conn.execute(
                """INSERT INTO regions(region_id, region_name, administrative_level,
                   parent_region_id, administrative_code, monitored)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(region_id) DO UPDATE SET region_name=excluded.region_name,
                     administrative_level=excluded.administrative_level,
                     parent_region_id=excluded.parent_region_id,
                     administrative_code=excluded.administrative_code,
                     monitored=excluded.monitored""",
                (r["region_id"], r["region_name"], r["administrative_level"],
                 r.get("parent_region_id"), r.get("administrative_code"),
                 1 if r.get("monitored", True) else 0))
        for d in regions.get("central_departments", []):
            self.conn.execute(
                """INSERT INTO departments(department_name, region_id, department_type, aliases)
                   VALUES(?,?,?,?)
                   ON CONFLICT(department_name, region_id) DO UPDATE SET
                     department_type=excluded.department_type, aliases=excluded.aliases""",
                (d["department_name"], "CN", d.get("department_type", "functional"),
                 json.dumps(d.get("aliases", []), ensure_ascii=False)))
        for s in settings.load_sources():
            dept_id = self._upsert_department(s)
            notes = json.dumps({"extra": s.get("extra", {}),
                                "remark": s.get("remark", "")}, ensure_ascii=False)
            key = s.get("source_id")
            existing = self.conn.execute(
                "SELECT source_id FROM sources WHERE source_key=? OR source_url=?",
                (key, s["source_url"])).fetchone()
            if existing:
                self.conn.execute(
                    """UPDATE sources SET
                       department_id=COALESCE(?, department_id), region_id=?, column_name=?,
                       source_url=?, source_type=?, domains_hint=?, collection_method=?,
                       check_frequency=?, enabled=?, verification_status=?, notes=?,
                       source_key=COALESCE(source_key, ?) WHERE source_id=?""",
                    (dept_id, s["region_id"], s["column_name"], s["source_url"],
                     s["source_type"], s.get("domains_hint", ""), s["collection_method"],
                     s.get("check_frequency", "daily"), 1 if s.get("enabled", True) else 0,
                     s.get("verification_status", "unverified"), notes, key, existing[0]))
            else:
                self.conn.execute(
                    """INSERT INTO sources(department_id, region_id, column_name, source_url,
                       source_type, domains_hint, collection_method, check_frequency, enabled,
                       verification_status, notes, source_key)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (dept_id, s["region_id"], s["column_name"], s["source_url"],
                     s["source_type"], s.get("domains_hint", ""),
                     s["collection_method"], s.get("check_frequency", "daily"),
                     1 if s.get("enabled", True) else 0,
                     s.get("verification_status", "unverified"), notes, key))
        self.conn.commit()

    def _upsert_department(self, s: dict):
        if not s.get("department_name"):
            return None
        row = self.conn.execute(
            "SELECT department_id FROM departments WHERE department_name=? AND region_id=?",
            (s["department_name"], s.get("region_id"))).fetchone()
        if row:
            return row[0]
        cur = self.conn.execute(
            "INSERT INTO departments(department_name, region_id, department_type) "
            "VALUES(?,?,?)",
            (s["department_name"], s.get("region_id"), s.get("department_type", "local")))
        return cur.lastrowid
