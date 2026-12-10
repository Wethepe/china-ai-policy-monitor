# -*- coding: utf-8 -*-
"""富化流水线：选片（新增优先→历史积压）→ LLM → 结果落库（幂等）。

状态映射（沿用现有状态机，不推翻）：
- classified & is_policy & relevance=high|medium → included（needs_review时仍included
  但review_status=pending，供网页/推送展示"需人工核验"）；
- classified & relevance=low → included + relevance='C' 等价low（保留在库与审计，
  网页正式列表默认不展示low）；
- classified & is_policy=false → excluded（保留摘要与理由供审计）；
- validation_failed → classification_failed_retryable（next_retry_at退避）；
- pending（无Key/达上限）→ classification_pending，不写history垃圾记录。

幂等：
- 同一 policy 已用相同 enrichment_version 成功处理且 content_hash 未变 → 跳过不重复付费；
- 标签/领域/部门关联 INSERT OR IGNORE，重复运行不产生重复关联；
- 失败时清除本次不完整字段但保留历史成功结果（仅当上次也是本次版本未成功时才清）。
"""
from __future__ import annotations

import json
import logging
import sqlite3

from src import settings
from src.database import init_db, now_iso, now_iso_plus_seconds
from src.enrich import (CONCRETE_DOMAINS as CONCRETE_CODES, ENRICHMENT_VERSION,
                        Enricher, LAYER_PRIORITY, load_tags, rule_low_result,
                        signal_layer, tags_supported_in_text)

logger = logging.getLogger(__name__)

# 可富化状态：等待LLM处理的所有队列态
ENRICHABLE_STATUSES = ("fetched", "classification_pending",
                       "classification_failed_retryable", "review_pending")


def _body_fingerprint(full_text: str) -> str:
    import hashlib
    return hashlib.sha256((full_text or "").encode("utf-8")).hexdigest()[:16]


class EnrichPipeline:
    def __init__(self, db_path: str, model: str = None, max_cost: float = None,
                 max_items: int = None):
        self.db_path = str(db_path)
        self.conn: sqlite3.Connection = init_db(self.db_path)
        self.enricher = Enricher(self.db_path, model=model, max_cost=max_cost,
                                 max_items=max_items)

    # ---------------- 选片 ----------------
    def select_batch(self, limit: int, new_first: bool = True,
                     retry_failed: bool = False,
                     include_weak: bool = False) -> list:
        """两级优先级选片：当天新增优先，然后历史积压。

        分层策略（用户决策：只跑高优先级）：
        - L1_ai/L3_shell 送LLM（L3为新闻外壳，正文短，额度消费少）；
        - L0_nosignal 由 _enrich_one 规则判low（不入LLM，保留审计）；
        - L2_weak 默认不选——保留在待处理队列，网页可见，
          include_weak=True（CLI --include-weak）时才送LLM。
        已用当前版本成功处理且正文未变的跳过（防重复付费）。
        队列覆盖：
        - fetched/classification_pending/classification_failed_retryable（主队列）；
        - included但为旧v4分类（enrichment_version为空）——重富化到v1；
        - review_pending——正文完整的（content_completeness='complete'）允许处理，
          结果仍保留needs_review语义；正文不完整的维持人工队列不动。
        """
        day_begin = now_iso()[:10] + " 00:00:00"
        cols = ("policy_id, title, full_text, content_hash, enrichment_version, "
                "classification_json, classification_status, processing_status, "
                "first_seen_at")
        skip_cond = ("(enrichment_version IS NULL OR enrichment_version != ? "
                     "OR content_hash IS NULL OR content_hash='')")
        params_skip = [ENRICHMENT_VERSION]
        status_in = ("('fetched','classification_pending',"
                     "'classification_failed_retryable','included','review_pending')")
        # 用户决策（11-11）：AI尽力判——review_pending只要有可用文本
        # （正文>100字或官方摘要>80字）就送LLM；完全无文本的留给
        # 归档处理（_archive_incomplete：静默归档只留链接标题）
        # 第三轮#1整改：长度门槛并入OR分支——此前外层
        # AND length(full_text)>100 一票否决，"摘要顶上"分支不可达，
        # 正文短但摘要可用的条目既进不了LLM也够不着归档（永久卡死）。
        extra_cond = ("AND (processing_status NOT IN ('included','review_pending') "
                      "OR (processing_status='included' AND "
                      "(classification_mode IS NULL OR classification_mode!='llm' "
                      " OR enrichment_version IS NULL)) "
                      "OR (processing_status='review_pending' AND ("
                      "length(COALESCE(full_text,''))>100 OR "
                      "length(COALESCE(official_summary,''))>80))) "
                      "AND (length(COALESCE(full_text,''))>100 "
                      "OR length(COALESCE(official_summary,''))>80 "
                      "OR processing_status NOT IN ('review_pending'))")
        base = ("SELECT %s FROM policies WHERE processing_status IN %s %s AND %s"
                % (cols, status_in, extra_cond, skip_cond))
        rows = []
        if new_first:
            sql = base + " AND first_seen_at>=? ORDER BY policy_id LIMIT ?"
            rows = self.conn.execute(sql, [*params_skip, day_begin, limit]).fetchall()
        if len(rows) < limit:
            excl = ",".join(str(r["policy_id"]) for r in rows) or "0"
            sql2 = (base + " AND policy_id NOT IN (%s) ORDER BY policy_id LIMIT ?"
                    % excl)
            rows += self.conn.execute(sql2, [*params_skip, limit - len(rows)]).fetchall()
        # 过滤：同版本已成功（classification_status=classified 且 enrichment_version
        # 匹配 且json里有该版本标记）→ 跳过；L2弱信号默认不选（留待处理队列）
        out = []
        for r in rows:
            if self._already_enriched(r):
                continue
            if not include_weak and signal_layer(
                    r["title"], r["full_text"])[0] == "L2_weak":
                continue
            out.append(r)
        # 分层排序（第十三轮）：新增优先组内仍按层排（强AI信号先消费额度），
        # 积压组整体在后。用选取顺序标记组别：new_first先选的即新增组。
        new_ids = set()
        if new_first:
            day_begin = now_iso()[:10] + " 00:00:00"
            for r in out:
                if (r["first_seen_at"] or "") >= day_begin:
                    new_ids.add(r["policy_id"])
        out.sort(key=lambda r: (
            0 if r["policy_id"] in new_ids else 1,          # 新增优先组
            LAYER_PRIORITY.get(signal_layer(r["title"], r["full_text"])[0], 3),
            r["policy_id"]))
        return out

    def _already_enriched(self, row) -> bool:
        if row["enrichment_version"] != ENRICHMENT_VERSION:
            return False
        if row["classification_status"] != "classified":
            return False
        try:
            cj = json.loads(row["classification_json"] or "{}")
        except Exception:
            return False
        return cj.get("enrichment_version") == ENRICHMENT_VERSION

    # ---------------- dry-run ----------------
    def dry_run(self, limit: int, new_first=True, include_weak=False) -> dict:
        rows = self.select_batch(limit, new_first, include_weak=include_weak)
        return {
            "would_process": len(rows),
            "llm_enabled": self.enricher.enabled,
            "model": self.enricher.model,
            "version": ENRICHMENT_VERSION,
            "items": [{"policy_id": r["policy_id"],
                       "title": (r["title"] or "")[:60],
                       "status": r["processing_status"],
                       "text_len": len(r["full_text"] or "")} for r in rows],
        }

    # ---------------- 主流程 ----------------
    def run(self, limit: int, new_first=True, retry_failed=False,
            run_trigger="manual", include_weak=False,
            concurrency: int = None) -> dict:
        cur = self.conn.execute(
            "INSERT INTO enrich_runs(started_at, trigger, model, classification_version) "
            "VALUES(?,?,?,?)",
            (now_iso(), run_trigger, self.enricher.model if self.enricher.enabled else None,
             ENRICHMENT_VERSION))
        run_id = cur.lastrowid
        self.conn.commit()
        stats = {"attempted": 0, "succeeded": 0, "failed": 0, "skipped": 0,
                 "cached": 0, "pending_nokey": 0}
        if not self.enricher.enabled:
            # 无Key：不调用LLM，标记pending，不算失败
            stats["pending_nokey"] = 1
            logger.info("LLM未配置API Key：富化未运行（采集/网页不受影响）")
            self._finish_run(run_id, stats, limit_reached="no_api_key")
            return {"run_id": run_id, "llm_used": False, **stats}
        rows = self.select_batch(limit, new_first, retry_failed,
                                 include_weak=include_weak)
        # 并发IO+串行落库：阶段1主线程读meta → 阶段2线程池只做LLM网络IO
        # （绝不触碰self.conn）→ 阶段3主线程按序落库（SQLite单写锁安全）。
        n_workers = int(concurrency if concurrency is not None
                        else settings.LLM_CONCURRENCY)
        self.enricher.n_workers_hint = max(1, n_workers)
        if n_workers <= 1:
            outcomes = [self._enrich_one(r) for r in rows]
        else:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            tasks = []
            for r in rows:
                full_text = r["full_text"] or ""
                # 正文不足用官方摘要顶上（与串行路径一致）
                if len(full_text) <= 100:
                    summ_row = self.conn.execute(
                        "SELECT official_summary FROM policies WHERE policy_id=?",
                        (r["policy_id"],)).fetchone()
                    summ = (summ_row["official_summary"] or "") if summ_row else ""
                    if len(summ) > 80:
                        full_text = "【官方摘要】" + summ
                layer, layer_reason = signal_layer(r["title"], full_text)
                tasks.append({"pid": r["policy_id"], "title": r["title"],
                              "full_text": full_text,
                              "meta": self._load_meta(r["policy_id"]),
                              "layer": layer, "layer_reason": layer_reason})
            task_by_pid = {t["pid"]: t for t in tasks}
            # as_completed：每条IO完成立即回主线程落库（不攒批，
            # 崩溃时已落库成果保留；落库串行保证SQLite写安全）
            outcome_by_pid = {}
            with ThreadPoolExecutor(max_workers=n_workers) as pool:
                futs = {pool.submit(self._call_one, t): t["pid"] for t in tasks}
                for fut in as_completed(futs):
                    pid = futs[fut]
                    try:
                        oc = fut.result()
                    except Exception as e:
                        logger.exception("并发IO异常 policy=%s: %s", pid, e)
                        outcome_by_pid[pid] = "failed"
                        continue
                    t = task_by_pid[pid]
                    if oc["kind"] == "rule_low":
                        outcome_by_pid[pid] = self._commit_rule_low(
                            t["pid"], t["title"], t["layer_reason"])
                    else:
                        outcome_by_pid[pid] = self._commit_llm_outcome(
                            t["pid"], oc["out"])
            outcomes = [outcome_by_pid.get(t["pid"], "failed") for t in tasks]
        for out in outcomes:
            if out is None:
                stats["failed"] += 1
                continue
            stats["attempted"] += 1
            if out == "cached":
                stats["cached"] += 1
                stats["succeeded"] += 1
            elif out == "classified":
                stats["succeeded"] += 1
            elif out == "rule_low":
                stats["rule_low"] = stats.get("rule_low", 0) + 1
                stats["succeeded"] += 1
            elif out == "pending":
                stats["pending_nokey"] += 1
            else:
                stats["failed"] += 1
        # 静默归档正文/摘要都不可得的积压（用户决策：只留标题链接，不披露）
        try:
            stats["archived_incomplete"] = self._archive_incomplete()
        except Exception as e:
            logger.warning("静默归档失败(忽略): %s", e)
        self._finish_run(run_id, stats, limit_reached=self.enricher.limit_reached)
        result = {"run_id": run_id, "llm_used": True, **stats,
                  "metrics": dict(self.enricher.metrics)}
        result["cost_total"] = round(self.enricher.batch_cost, 6)
        result["currency"] = self.enricher.metrics["currency"]
        result["limit_reached"] = self.enricher.limit_reached
        return result

    def _archive_incomplete(self) -> int:
        """静默归档：正文和摘要都拿不到的review_pending条目（用户决策11-11）。

        只保留标题+原文链接（canonical_url本来就在），状态改为
        'archived_incomplete'——不进任何前端展示列表，不出错不告警，
        数据完整保留在库中可随时反查。
        """
        rows = self.conn.execute(
            """SELECT policy_id FROM policies WHERE processing_status='review_pending'
               AND length(COALESCE(full_text,''))<=100
               AND length(COALESCE(official_summary,''))<=80""").fetchall()
        n = 0
        for r in rows:
            self.conn.execute(
                """UPDATE policies SET processing_status='archived_incomplete',
                   last_error=COALESCE(last_error,'') ||
                   '；正文不可得已静默归档（仅保留标题与链接）',
                   updated_at=? WHERE policy_id=?""",
                (now_iso(), r["policy_id"]))
            n += 1
        if n:
            self.conn.commit()
            logger.info("静默归档正文不可得条目: %s", n)
        return n

    def _finish_run(self, run_id, stats, limit_reached=""):
        self.conn.execute(
            """UPDATE enrich_runs SET finished_at=?, items_attempted=?, items_succeeded=?,
               items_failed=?, items_skipped=?, items_cached=?, llm_calls=?,
               prompt_tokens=?, completion_tokens=?, cost_total=?, unknown_token_events=?,
               currency=?, limit_reached=? WHERE run_id=?""",
            (now_iso(), stats.get("attempted", 0), stats.get("succeeded", 0),
             stats.get("failed", 0), stats.get("skipped", 0), stats.get("cached", 0),
             self.enricher.metrics["http_requests"],
             self.enricher.metrics["prompt_tokens"],
             self.enricher.metrics["completion_tokens"],
             self.enricher.batch_cost,
             self.enricher.metrics["unknown_token_events"],
             self.enricher.metrics["currency"], limit_reached, run_id))
        self.conn.commit()

    # ---------------- 单条 ----------------
    def _enrich_one(self, row) -> str:
        """完整处理一条（串行模式直接调用；并发模式被拆为_prepare/_call/_commit）。"""
        pid = row["policy_id"]
        full_text = row["full_text"] or ""
        # 正文不足时用官方摘要顶上（AI尽力判：有摘要就能判个大概）
        if len(full_text) <= 100:
            row2 = self.conn.execute(
                "SELECT official_summary FROM policies WHERE policy_id=?",
                (pid,)).fetchone()
            summ = (row2["official_summary"] or "") if row2 else ""
            if len(summ) > 80:
                full_text = "【官方摘要】" + summ
        meta = self._load_meta(pid)
        layer, layer_reason = signal_layer(row["title"], full_text)
        if layer == "L0_nosignal":
            return self._commit_rule_low(pid, row["title"], layer_reason)
        out = self.enricher.enrich(row["title"], full_text, meta)
        return self._commit_llm_outcome(pid, out)

    # -- 阶段1（主线程）：准备meta（读DB）--
    def _load_meta(self, pid: int) -> dict:
        src = self.conn.execute(
            """SELECT s.column_name, dep.department_name FROM policy_sources ps
               JOIN sources s USING(source_id)
               LEFT JOIN departments dep ON dep.department_id=s.department_id
               WHERE ps.policy_id=? AND ps.is_canonical=1 LIMIT 1""",
            (pid,)).fetchone()
        issuers = []
        try:
            issuers = [str(x) for x in json.loads(
                self.conn.execute("SELECT issuer_names FROM policies WHERE policy_id=?",
                                  (pid,)).fetchone()[0] or "[]") if str(x).strip()]
        except Exception:
            pass
        return {"issuer": "、".join(issuers[:3]),
                "source_column": src["column_name"] if src else ""}

    # -- 阶段2（工作线程）：纯IO无DB——L0规则判定或LLM调用 --
    def _call_one(self, task) -> dict:
        """task = {pid, title, full_text, meta, layer, layer_reason}。
        返回 {kind: rule_low|llm, ...outcome}。绝不触碰self.conn。"""
        if task["layer"] == "L0_nosignal":
            return {"kind": "rule_low", "pid": task["pid"],
                    "result": rule_low_result(task["title"], task["layer_reason"])}
        out = self.enricher.enrich(task["title"], task["full_text"], task["meta"])
        return {"kind": "llm", "pid": task["pid"], "out": out}

    # -- 阶段3（主线程）：落库 --
    def _commit_rule_low(self, pid, title, layer_reason) -> str:
        result = rule_low_result(title, layer_reason)
        try:
            self.conn.execute(
                """INSERT INTO classification_history(policy_id, classification_mode,
                   model, prompt_version, rule_version, executed_at, raw_output,
                   validated, error, prompt_tokens, completion_tokens, cache_key,
                   cost_estimated, call_status, finish_reason)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, "rule_low", None, ENRICHMENT_VERSION, "tags_v%s" %
                 load_tags().version, now_iso(),
                 json.dumps(result, ensure_ascii=False)[:20000], 1,
                 None, None, None, None, 0.0, "rule_low", None))
            self._apply_result(pid, result, cached=False)
            return "rule_low"
        except sqlite3.Error:
            logger.exception("rule_low落库失败 policy=%s", pid)
            self.conn.rollback()
            return "failed"

    def _commit_llm_outcome(self, pid, out) -> str:
        status = out.get("status")
        usage = out.get("usage") or {}
        cost = None
        if usage:
            cost = self.enricher.settings.llm_cost(usage.get("prompt_tokens") or 0,
                                                   usage.get("completion_tokens") or 0)
        try:
            if status == "pending":
                # 无Key/达上限：置classification_pending（若无既有成功结果），不写history
                self.conn.execute(
                    "UPDATE policies SET processing_status=CASE WHEN "
                    "classification_status='classified' THEN processing_status "
                    "ELSE 'classification_pending' END WHERE policy_id=?", (pid,))
                self.conn.commit()
                return "pending"
            # 写history（成功+失败都写）
            self.conn.execute(
                """INSERT INTO classification_history(policy_id, classification_mode, model,
                   prompt_version, rule_version, executed_at, raw_output, validated, error,
                   prompt_tokens, completion_tokens, cache_key, cost_estimated, call_status,
                   finish_reason)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, "llm", self.enricher.model, ENRICHMENT_VERSION, "tags_v%s" %
                 load_tags().version, now_iso(),
                 (out.get("raw") or json.dumps(out.get("result") or {},
                                               ensure_ascii=False))[:20000],
                 1 if status == "classified" else 0, out.get("error"),
                 usage.get("prompt_tokens"), usage.get("completion_tokens"),
                 out.get("cache_key"), cost, out.get("call_status", status),
                 out.get("finish_reason")))
            if status == "validation_failed":
                self._mark_failed(pid, out.get("error") or "")
                self.conn.commit()
                return "failed"
            # classified
            result = out["result"]
            cached = bool(out.get("cached"))
            self._apply_result(pid, result, cached)
            return "cached" if cached else "classified"
        except sqlite3.Error:
            logger.exception("富化落库失败 policy=%s", pid)
            try:
                self.conn.rollback()
            except Exception:
                pass
            return "failed"

    def _mark_failed(self, pid: int, error: str):
        n = self.conn.execute(
            "SELECT COALESCE(classification_attempts,0) FROM policies WHERE policy_id=?",
            (pid,)).fetchone()[0]
        att = n + 1
        # 内容安全拦截：重试无意义，直接人工队列并置needs_review
        if "content_filtered" in (error or ""):
            new_status = "review_pending"
            retry_at = None
        else:
            new_status = ("review_pending" if att >= settings.LLM_MAX_ATTEMPTS * 2
                          else "classification_failed_retryable")
            retry_at = now_iso_plus_seconds(
                settings.RETRY_BACKOFF_BASE * (2 ** min(5, n)))
        # 只清本次失败产生的不完整字段（此前无成功结果时）
        self.conn.execute(
            """UPDATE policies SET classification_attempts=?, last_attempt_at=?,
               last_error=?, next_retry_at=?, processing_status=?,
               classification_status='validation_failed', classification_mode='llm',
               needs_review=CASE WHEN ?='review_pending' THEN 1 ELSE needs_review END,
               updated_at=?
               WHERE policy_id=? AND classification_status IS NOT 'classified'""",
            (att, now_iso(), error[:300], retry_at,
             new_status, new_status, now_iso(), pid))

    def _apply_result(self, pid: int, result: dict, cached: bool):
        rel_code = {"high": "A", "medium": "B", "low": "C"}[result["relevance"]]
        cj = json.dumps(result, ensure_ascii=False)
        try:
            self.conn.execute("BEGIN")
            if not result["is_policy"]:
                # 非政策：excluded，保留摘要/理由审计
                self._clear_relations(pid)
                self.conn.execute(
                    """UPDATE policies SET processing_status='excluded',
                       relevance=NULL, primary_domain=NULL, summary=?,
                       classification_reason=?, classification_json=?,
                       classification_mode='llm', classification_status='classified',
                       classification_version=?, enrichment_version=?, needs_review=0,
                       review_status=NULL, next_retry_at=NULL, last_error=NULL,
                       classification_attempts=0, updated_at=? WHERE policy_id=?""",
                    (result["summary"], result["reason"], cj,
                     self.enricher.model,
                     result.get("enrichment_version", ENRICHMENT_VERSION),
                     now_iso(), pid))
                self.conn.execute(
                    "UPDATE discovered_items SET process_state='done' WHERE policy_id=?",
                    (pid,))
                self.conn.execute("COMMIT")
                return
            # 领域（幂等：先删后插）
            self.conn.execute("DELETE FROM policy_domains WHERE policy_id=?", (pid,))
            pd = result["primary_domain"]
            for dom in result["domains"]:
                if dom in ("01", "02", "03", "04", "05"):
                    self.conn.execute(
                        "INSERT OR IGNORE INTO policy_domains(policy_id, domain_id, "
                        "is_primary) VALUES(?,?,?)",
                        (pid, dom, 1 if dom == pd else 0))
            # 标签：受控 + 正文证据支持（幂等 INSERT OR IGNORE）
            full_text = self.conn.execute(
                "SELECT full_text FROM policies WHERE policy_id=?", (pid,)).fetchone()[0]
            supported = tags_supported_in_text(result["tags"], full_text, load_tags())
            for tag in supported:
                self.conn.execute(
                    "INSERT OR IGNORE INTO tags(tag_name) VALUES(?)", (tag,))
                tid = self.conn.execute("SELECT tag_id FROM tags WHERE tag_name=?",
                                        (tag,)).fetchone()[0]
                self.conn.execute(
                    "INSERT OR IGNORE INTO policy_tags(policy_id, tag_id) VALUES(?,?)",
                    (pid, tid))
            result_out = dict(result, tags=supported)
            cj = json.dumps(result_out, ensure_ascii=False)
            review = "pending" if result["needs_review"] else None
            enrich_ver = result.get("enrichment_version", ENRICHMENT_VERSION)
            # low：included但relevance=C；正式列表默认不展示low
            self.conn.execute(
                """UPDATE policies SET processing_status='included', relevance=?,
                   primary_domain=?, summary=?, classification_reason=?,
                   classification_json=?, classification_mode='llm',
                   classification_status='classified', classification_version=?,
                   enrichment_version=?, needs_review=?, review_status=?,
                   next_retry_at=NULL, last_error=NULL, classification_attempts=0,
                   updated_at=? WHERE policy_id=?""",
                (rel_code, pd if pd in CONCRETE_CODES else ("99" if pd else None),
                 result["summary"], result["reason"], cj,
                 self.enricher.model, enrich_ver,
                 1 if result["needs_review"] else 0, review, now_iso(), pid))
            self.conn.execute(
                "UPDATE discovered_items SET process_state='done' WHERE policy_id=?",
                (pid,))
            self.conn.execute("COMMIT")
        except Exception:
            try:
                self.conn.execute("ROLLBACK")
            except Exception:
                pass
            logger.exception("富化结果落库失败 policy=%s", pid)
            raise

    def _clear_relations(self, pid: int):
        self.conn.execute("DELETE FROM policy_domains WHERE policy_id=?", (pid,))
        self.conn.execute("DELETE FROM policy_tags WHERE policy_id=?", (pid,))

    # ---------------- 发文单位回填（确定性，免费） ----------------
    def backfill_issuers(self, limit: int = 500) -> dict:
        """对有正文但issuer为空/无证据JSON的政策重跑确定性发文单位提取。

        - 无issuer_extraction（旧数据）即使issuer_names非空也重提（修正历史错误切割）；
        - 已有issuer_extraction的跳过（幂等）；
        - 不覆盖人工修正（classification_mode='human'）；
        - 关联表幂等。
        """
        from src.metadata import parse_policy_metadata
        rows = self.conn.execute(
            """SELECT policy_id, title, full_text FROM policies
               WHERE length(COALESCE(full_text,''))>100
               AND (issuer_extraction IS NULL OR length(trim(issuer_extraction))<3)
               ORDER BY policy_id LIMIT ?""", (limit,)).fetchall()
        n_filled, n_dept = 0, 0
        for r in rows:
            src = self.conn.execute(
                """SELECT dep.department_name FROM policy_sources ps
                   JOIN sources s USING(source_id)
                   LEFT JOIN departments dep ON dep.department_id=s.department_id
                   WHERE ps.policy_id=? AND ps.is_canonical=1 LIMIT 1""",
                (r["policy_id"],)).fetchone()
            meta = parse_policy_metadata(r["title"], r["full_text"] or "",
                                         source_dept=src["department_name"] if src else "")
            ev_list = meta.issuer_evidence
            if not ev_list:
                continue
            names = [e.name for e in ev_list]
            payload = json.dumps({
                "issuers": [{"name": e.name, "normalized": e.normalized,
                             "source": e.source, "confidence": e.confidence,
                             "supporting_text": e.supporting_text} for e in ev_list],
                "flags": meta.issuer_flags,
            }, ensure_ascii=False)
            self.conn.execute(
                """UPDATE policies SET issuer_names=?, issuer_extraction=?
                   WHERE policy_id=? AND (classification_mode IS DISTINCT FROM 'human')""",
                (json.dumps(names, ensure_ascii=False), payload, r["policy_id"]))
            n_filled += 1
            n_dept += self._write_departments_evidence(r["policy_id"], ev_list,
                                                       meta.issuer_flags)
        self.conn.commit()
        return {"scanned": len(rows), "issuer_filled": n_filled,
                "dept_links": n_dept}

    def _write_departments_evidence(self, pid: int, evidences, flags: dict) -> int:
        """写入policy_departments（含来源/置信度/证据），幂等。"""
        region_id = self.conn.execute(
            "SELECT region_id FROM policies WHERE policy_id=?", (pid,)).fetchone()
        region_id = region_id[0] if region_id else None
        # 清掉本表里本政策的deterministic来源行，保留manual
        self.conn.execute(
            "DELETE FROM policy_departments WHERE policy_id=? "
            "AND (extraction_source IS NULL OR extraction_source!='manual')", (pid,))
        n = 0
        # CHECK约束只认 deterministic/official_api/html_metadata/llm/manual；
        # 提取链的text_head/text_tail/title都是确定性来源，统一归deterministic，
        # 原始方法名保留在policies.issuer_extraction JSON里。
        src_map = {"text_head": "deterministic", "text_tail": "deterministic",
                   "title": "deterministic"}
        for i, ev in enumerate(evidences[:8]):
            row = self.conn.execute(
                "SELECT department_id FROM departments WHERE department_name=? LIMIT 1",
                (ev.normalized,)).fetchone()
            if not row:
                row = self.conn.execute(
                    "SELECT department_id FROM departments WHERE department_name=? LIMIT 1",
                    (ev.name,)).fetchone()
            if not row:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO departments(department_name, region_id, "
                    "department_type, aliases) VALUES(?,?,?,?)",
                    (ev.normalized, region_id, "auto_created",
                     json.dumps([ev.normalized, ev.name], ensure_ascii=False)))
                if cur.rowcount:
                    row = self.conn.execute(
                        "SELECT department_id FROM departments WHERE department_name=? "
                        "AND department_type='auto_created' LIMIT 1",
                        (ev.normalized,)).fetchone()
                else:
                    row = self.conn.execute(
                        "SELECT department_id FROM departments WHERE department_name=? "
                        "LIMIT 1", (ev.normalized,)).fetchone()
            if not row:
                continue
            self.conn.execute(
                "INSERT OR IGNORE INTO policy_departments(policy_id, department_id, "
                "is_lead, extraction_source, extraction_confidence, supporting_text) "
                "VALUES(?,?,?,?,?,?)",
                (pid, row[0], 1 if i == 0 else 0,
                 src_map.get(ev.source, ev.source), ev.confidence,
                 ev.supporting_text[:200]))
            n += 1
        return n
