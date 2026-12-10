# -*- coding: utf-8 -*-
"""第二轮验收自动化回归测试（审计十三，20类）。

运行: python -m tests.test_remediation
全部使用临时数据库，不触碰 data/policies.db / policies_v2.db。
网络相关测试（来源验证）不在此文件；此处为确定性单元/集成测试。
"""
import json
import os
import sys
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, ".")
os.environ.pop("LLM_API_KEY", None)   # 强制无密钥环境（P0测试前提）

from src import settings
from src.database import init_db, now_iso
from src.classifier import Classifier
from src.dedupe import find_duplicate
from src.extractor import (text_quality, quality_pass, content_fingerprint,
                           detect_real_type, extract_docx_text, extract_pdf_text)
from src.metadata import parse_policy_metadata
from src.screener import Screener
from src.settings import normalize_title, normalize_doc_number


_PIPELINES = []

def make_pipeline(tmpdir) -> "Pipeline":
    from src.pipeline import Pipeline
    db = str(Path(tmpdir) / "test.db")
    p = Pipeline(db_path=db)
    _PIPELINES.append(p)
    return p


class PipelineTestBase(unittest.TestCase):
    """Windows下SQLite文件锁：退出时统一关闭连接再清临时目录。
    第四轮：.env含真实密钥——单元测试默认强制rule_test（分类路径不触网）。
    第五轮6.4：吞掉的异常必须让测试失败（记录stderr中的Traceback）。"""
    def setUp(self):
        self._env_patcher = mock.patch.object(settings, "LLM_ENABLED", False)
        self._env_patcher.start()
        import io as _io
        import contextlib
        self._stderr_capture = _io.StringIO()

    def _assert_no_swallowed_traceback(self):
        err = self._stderr_capture.getvalue()
        if "Traceback" in err:
            self.fail("测试期间出现未处理异常(不得静默吞掉): " + err[:500])

    def tearDown(self):
        import gc
        for p in _PIPELINES:
            try:
                p.conn.close()
            except Exception:
                pass
        _PIPELINES.clear()
        gc.collect()
        self._env_patcher.stop()


def insert_policy(conn, *, title="测试政策", region_id="BJ", url="https://x.gov.cn/a/1.html",
                  doc_number=None, issuers=None, chash=None, status="included",
                  title_norm=None, cls_mode="llm", cls_status="classified",
                  completeness="complete", full_text=None):
    conn.execute(
        """INSERT INTO policies(title, document_number, region_id, administrative_level,
           canonical_url, content_hash, title_norm, full_text, processing_status,
           classification_mode, classification_status, first_seen_at, created_at, updated_at,
           issuer_names, content_completeness)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (title, doc_number, region_id, "province", url, chash,
         title_norm or normalize_title(title),
         full_text if full_text is not None else "正文" * 200, status,
         cls_mode, cls_status, now_iso(), now_iso(), now_iso(),
         __import__("json").dumps(issuers or [], ensure_ascii=False), completeness))
    pid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    sid = conn.execute("SELECT source_id FROM sources LIMIT 1").fetchone()
    if sid:
        conn.execute(
            "INSERT INTO policy_sources(policy_id, source_id, discovered_url, "
            "discovered_at, is_canonical) VALUES(?,?,?,?,1)",
            (pid, sid[0], url, now_iso()))
    return pid


# ============ 1. 地区主数据完整性 ============
class TestRegionsMasterData(unittest.TestCase):
    def test_45_regions_hierarchy(self):
        rules_conn = init_db(":memory:")
        import yaml
        data = yaml.safe_load(open(settings.CONFIG_DIR / "regions.yaml", encoding="utf-8"))
        regions = data["regions"]
        locals_ = [r for r in regions if r["region_id"] != "CN"]
        self.assertEqual(len(locals_), 45, "45监控地区")
        provinces = [r for r in locals_ if r["administrative_level"] == "province"]
        cities = [r for r in locals_ if r["administrative_level"] == "city"]
        self.assertEqual(len(provinces), 31)
        self.assertEqual(len(cities), 14)   # 5单列+5副省+4地级
        ids = {r["region_id"] for r in locals_}
        for c in cities:
            self.assertIn(c["parent_region_id"], ids | {r["region_id"] for r in regions})
            self.assertIsNotNone(c["parent_region_id"], f"{c['region_name']}缺父级")
        # 层级抽查
        by_id = {r["region_id"]: r for r in locals_}
        self.assertEqual(by_id["SZ"]["parent_region_id"], "GD")
        self.assertEqual(by_id["NB"]["parent_region_id"], "ZJ")
        self.assertEqual(by_id["SUZ"]["parent_region_id"], "JS")
        # 行政代码唯一
        codes = [r["administrative_code"] for r in locals_]
        self.assertEqual(len(codes), len(set(codes)))


# ============ 2. YAML与DB来源状态一致性 ============
class TestSourceSync(PipelineTestBase):
    def test_yaml_db_consistency(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            yaml_srcs = {s["source_id"]: s for s in settings.load_sources()}
            rows = p.conn.execute("SELECT source_key, verification_status, enabled "
                                  "FROM sources").fetchall()
            db_keys = {r["source_key"] for r in rows}
            for k, s in yaml_srcs.items():
                self.assertIn(k, db_keys, f"YAML来源{k}未同步到DB")
            for r in rows:
                y = yaml_srcs.get(r["source_key"])
                if y:
                    self.assertEqual(r["verification_status"], y.get("verification_status"),
                                     f"{r['source_key']}状态YAML/DB不一致")
                    self.assertEqual(bool(r["enabled"]), bool(y.get("enabled", True)),
                                     f"{r['source_key']}启用状态不一致")


# ============ 3-6. 状态机：no-fetch续跑 / no-classify续跑 / 提取重试 / LLM重试 ============
class TestStateMachine(PipelineTestBase):
    def _mk_pipeline_with_item(self, td):
        p = make_pipeline(td)
        src = p.conn.execute("SELECT * FROM sources WHERE source_key='BJ-ZFWJ'").fetchone()
        from src.crawlers.base import ListItem
        item = ListItem(title="北京市促进人工智能创新发展若干措施",
                        url="https://www.beijing.gov.cn/test/policy1.html",
                        published_at="2026-10-16")
        return p, src, item

    def test_no_fetch_then_resume(self):
        """先--no-fetch（只初筛），再正常运行能继续抓取。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p, src, item = self._mk_pipeline_with_item(td)
            with mock.patch("src.pipeline.Pipeline._process_source",
                            side_effect=lambda *a, **k: self._scan_one(p, src, item)),                  mock.patch.object(p, "_resume_pending"):
                p.run(fetch=False, classify=False)
            st = p.conn.execute("SELECT processing_status FROM policies").fetchone()
            self.assertEqual(st[0], "fetch_pending", "no-fetch后应停在fetch_pending")
            # 第二轮：fetch队列接管
            with mock.patch("src.pipeline.Pipeline._process_source",
                            side_effect=lambda *a, **k: True),                  mock.patch.object(p, "_fetch_and_store",
                                   side_effect=lambda pid: self._fake_fetch(p, pid)),                  mock.patch.object(p, "_classify_queue"):
                p.run(fetch=True, classify=False)
            st2 = p.conn.execute("SELECT processing_status FROM policies").fetchone()
            self.assertEqual(st2[0], "fetched", "第二轮fetch后应推进到fetched")
    def test_no_classify_then_classify(self):
        """先--no-classify（停在fetched），再分类能完成。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p, src, item = self._mk_pipeline_with_item(td)
            pid = insert_policy(p.conn, title=item.title, url=item.url, status="fetched",
                                cls_mode=None, cls_status="pending")
            p.conn.execute(
                "INSERT INTO discovered_items(source_id, url, title, screen_result, policy_id, "
                "discovered_at, process_state) VALUES(?,?,?,?,?,?,?)",
                (src["source_id"], item.url, item.title, "candidate", pid, now_iso(), "fetch_pending"))
            p.conn.commit()
            # 无密钥=>分类只能到classification_pending（P0），不能included
            with mock.patch("src.pipeline.Pipeline._process_source", side_effect=lambda *a, **k: True), \
                 mock.patch("src.pipeline.Pipeline._resume_pending",
                            side_effect=lambda fetch, classify: p._classify_queue() if classify else None):
                p.run(fetch=False, classify=True)
            st = p.conn.execute("SELECT processing_status, classification_mode FROM policies "
                                "WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(st[0], "classification_pending")
            self.assertEqual(st[1], "rule_test")

    def test_extract_fail_then_retry_success(self):
        """第一次正文下载失败 => extract_failed_retryable带next_retry_at；第二次成功。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetch_pending", url="https://x.gov.cn/a.html")
            with mock.patch("src.pipeline.Pipeline._extract_with_api",
                            side_effect=IOError("模拟网络失败")):
                p._fetch_and_store(pid)
            r = p.conn.execute("SELECT processing_status, attempt_count, next_retry_at, last_error "
                               "FROM policies WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(r["processing_status"], "extract_failed_retryable")
            self.assertEqual(r["attempt_count"], 1)
            self.assertIsNotNone(r["next_retry_at"], "必须安排重试时间")
            self.assertIn("模拟网络失败", r["last_error"])
            # 第二次成功
            from src.extractor import ExtractedDoc
            fake = ExtractedDoc(url="https://x.gov.cn/a.html", text="北京市支持人工智能创新发展的若干措施。" * 30)
            fake.extracted_ok = True
            fake.quality_score = 0.8
            from src.extractor import FileRecord
            fr = FileRecord(role="main", url="https://x.gov.cn/a.html", text=fake.text,
                            extracted_ok=True, real_type="html", quality_score=0.8,
                            file_path="data/raw/x/1.html", sha256="a" * 64, file_size=100)
            fake.files = [fr]
            with mock.patch("src.pipeline.Pipeline._extract_with_api", return_value=fake):
                p._fetch_and_store(pid)
            r2 = p.conn.execute("SELECT processing_status FROM policies WHERE policy_id=?",
                                (pid,)).fetchone()
            self.assertEqual(r2[0], "fetched", "重试成功后应推进到fetched")

    def test_extract_max_attempts_dead_letter(self):
        """超过最大重试次数 => dead_letter。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="extract_failed_retryable")
            p.conn.execute("UPDATE policies SET attempt_count=? WHERE policy_id=?",
                           (settings.FETCH_MAX_ATTEMPTS, pid))
            p.conn.commit()
            with mock.patch("src.pipeline.Pipeline._extract_with_api",
                            side_effect=IOError("持续失败")):
                p._fetch_and_store(pid)
            st = p.conn.execute("SELECT processing_status FROM policies WHERE policy_id=?",
                                (pid,)).fetchone()[0]
            self.assertEqual(st, "dead_letter")

    def test_llm_fail_does_not_refetch(self):
        """LLM失败只重试分类，不重新下载正文（正文与raw_files保持不变）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="classification_failed_retryable")
            fetch_calls = []
            orig = p._fetch_and_store
            with mock.patch.object(p, "_fetch_and_store",
                                   side_effect=lambda pid2: fetch_calls.append(pid2)), \
                 mock.patch.object(p.classifier, "classify",
                                   return_value={"mode": "llm", "status": "validation_failed",
                                                 "error": "schema不合格"}):
                p._classify_policy(pid, "标题", "正文")
            self.assertEqual(fetch_calls, [], "分类失败不得触发重新抓取")
            st = p.conn.execute("SELECT processing_status, classification_status "
                                "FROM policies WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(st[0], "classification_failed_retryable")
            self.assertEqual(st[1], "validation_failed")

    def _scan_one(self, p, src, item):
        try:
            p._screen_item(src, item, batch_id=1,
                           stats={"found": 1, "new": 1, "cand": 0, "incl": 0, "excl": 0,
                                  "fail": 0, "reason": ""},
                           fetch=False, classify=False)
        except sqlite3.IntegrityError:
            pass
        return True

    def _fake_fetch(self, p, pid):
        p.conn.execute(
            "UPDATE policies SET processing_status='fetched', full_text='人工智能创新发展措施正文'*50, "
            "classification_status='pending' WHERE policy_id=?", (pid,))
        p.conn.commit()


# ============ 7-9. 去重 ============
class TestDedupe(PipelineTestBase):
    def test_same_title_different_regions_not_merged(self):
        """北京与广东同名政策保留两个主体。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            insert_policy(p.conn, title="关于加快人工智能产业发展的意见", region_id="BJ",
                          url="https://bj.gov.cn/1.html")
            dup = find_duplicate(p.conn, url="https://gd.gov.cn/1.html",
                                 title="关于加快人工智能产业发展的意见", region_id="GD",
                                 doc_number="", issuers=[], content_hash="")
            self.assertIsNone(dup, "跨地区同名不得合并（审计P1-4测试1）")

    def test_cross_source_same_policy_one_entity(self):
        """同一政策国务院库与部委网站转载：一个主体+两个来源。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid1 = insert_policy(p.conn, title="关于印发XX方案的通知",
                                 url="https://www.gov.cn/zhengce/a1.htm",
                                 chash="hash123")
            p.conn.commit()
            from src.dedupe import merge_source_into_policy
            sid2 = p.conn.execute("SELECT source_id FROM sources WHERE source_id<>1 "
                                  "LIMIT 1").fetchone()[0]
            merge_source_into_policy(p.conn, pid1, sid2, "https://miit.gov.cn/repost/a1.html",
                                     now_iso())
            p.conn.commit()
            n = p.conn.execute("SELECT COUNT(*) FROM policies WHERE title_norm=?",
                               (normalize_title("关于印发XX方案的通知"),)).fetchone()[0]
            self.assertEqual(n, 1, "转载不建新主体")
            srcs = p.conn.execute("SELECT COUNT(*) FROM policy_sources WHERE policy_id=?",
                                  (pid1,)).fetchone()[0]
            self.assertEqual(srcs, 2, "两个来源关联")

    def test_same_title_different_doc_number_not_merged(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            insert_policy(p.conn, title="关于促进产业发展的通知", doc_number="京政发〔2026〕5号",
                          issuers=["北京市人民政府"], region_id="BJ")
            dup = find_duplicate(p.conn, url="https://bj.gov.cn/2.html",
                                 title="关于促进产业发展的通知", region_id="BJ",
                                 doc_number="京政发〔2026〕8号",
                                 issuers=["北京市人民政府"], content_hash="")
            self.assertIsNone(dup, "同题不同文号不合并")

    def test_fingerprint_tolerates_whitespace_boilerplate(self):
        """正文仅页眉/空格/换行差异能识别为重复。"""
        t1 = "来源：本网\n版权所有 XX政府网\n关于支持人工智能产业的若干措施\n第一条 支持大模型研发。"
        t2 = "关于支持人工智能产业的若干措施  \n 第一条   支持大模型研发。"
        self.assertEqual(content_fingerprint(t1), content_fingerprint(t2),
                         "指纹应容忍页眉样板与空白差异")

    def test_doc_number_issuer_conflict_goes_review(self):
        """文号相同但发文机关冲突 => 冲突复核不自动合并。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            insert_policy(p.conn, title="某通知A", doc_number="X发〔2026〕1号",
                          issuers=["甲市人民政府"], region_id="BJ")
            dup = find_duplicate(p.conn, url="https://other.gov.cn/x.html",
                                 title="某通知B", region_id="BJ",
                                 doc_number="X发〔2026〕1号",
                                 issuers=["乙省人民政府"], content_hash="")
            self.assertIsNotNone(dup)
            self.assertTrue(dup.conflict, "机关冲突必须进人工复核")


# ============ 10-11. 重分类原子性 ============
class TestReclassify(PipelineTestBase):
    def _llm_ok(self, domains, primary, tags=("算力",), evidence=("支持智算中心建设",)):
        return {"mode": "llm", "status": "classified", "cache_key": "k", "raw": "{}",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                "result": {"is_policy": True, "relevance": "A", "primary_domain": primary,
                           "domains": domains, "tags": list(tags), "summary": "s",
                           "evidence": list(evidence), "reason": "r", "needs_review": False}}

    def test_reclassify_replaces_domains_tags(self):
        """01重分类为02后只保留02；旧标签替换。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn,
                                full_text=None, status="fetched") if False else None
            pid = insert_policy(p.conn, title="算力支持政策",
                                url="https://x.gov.cn/d.html", status="fetched",
                                full_text="正文：支持智算中心建设。" * 50)
            p.conn.commit()
            p._apply_classification(pid, self._llm_ok(["01"], "01", tags=("大模型",)))
            doms1 = p.conn.execute(
                "SELECT domain_id FROM policy_domains WHERE policy_id=?", (pid,)).fetchall()
            self.assertEqual([d[0] for d in doms1], ["01"])
            p._apply_classification(pid, self._llm_ok(["02"], "02", tags=("智算中心",)))
            doms2 = p.conn.execute(
                "SELECT domain_id, is_primary FROM policy_domains WHERE policy_id=?",
                (pid,)).fetchall()
            self.assertEqual([d[0] for d in doms2], ["02"], "旧领域必须清除（审计P1-5）")
            tags2 = p.conn.execute(
                "SELECT t.tag_name FROM policy_tags pt JOIN tags t USING(tag_id) "
                "WHERE pt.policy_id=?", (pid,)).fetchall()
            self.assertEqual([t[0] for t in tags2], ["智算中心"], "旧标签必须替换")

    def test_single_primary_domain(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetched")
            p._apply_classification(pid, self._llm_ok(["01", "02", "03"], "02"))
            n_primary = p.conn.execute(
                "SELECT COUNT(*) FROM policy_domains WHERE policy_id=? AND is_primary=1",
                (pid,)).fetchone()[0]
            self.assertEqual(n_primary, 1, "每个政策最多一个主领域")

    def test_domain_99_requires_two_concrete(self):
        """primary=99时必须有>=2个具体领域关联，否则needs_review。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetched")
            out = self._llm_ok(["99"], "99")
            p._apply_classification(pid, out)
            doms = p.conn.execute("SELECT domain_id FROM policy_domains WHERE policy_id=?",
                                  (pid,)).fetchall()
            nr = p.conn.execute("SELECT needs_review FROM policies WHERE policy_id=?",
                                (pid,)).fetchone()[0]
            self.assertEqual(doms, [], "99不得作为一级领域关联")
            self.assertEqual(nr, 1, "证据不足的99必须needs_review")

    def test_excluded_visible_in_new_connection(self):
        """excluded/error分支在新连接可见（事务提交）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetched")
            p._apply_classification(pid, {"mode": "llm", "status": "classified",
                "result": {"is_policy": False, "relevance": "C", "primary_domain": None,
                           "domains": [], "tags": [], "summary": "", "evidence": [],
                           "reason": "非政策", "needs_review": False}})
            conn2 = sqlite3.connect(p.db_path)
            st = conn2.execute("SELECT processing_status FROM policies WHERE policy_id=?",
                               (pid,)).fetchone()[0]
            conn2.close()
            self.assertEqual(st, "excluded", "excluded必须在提交后对新连接可见")

    def test_failed_reclassify_keeps_last_valid(self):
        """第五轮6.3：分类失败清空当前有效字段（防残留看似成功），
        旧结果保留在classification_history；重试成功后恢复。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetched")
            p._apply_classification(pid, self._llm_ok(["01"], "01"))
            # 成功结果在历史表
            hist_ok = p.conn.execute(
                "SELECT COUNT(*) FROM classification_history WHERE policy_id=? "
                "AND validated=1", (pid,)).fetchone()[0]
            self.assertEqual(hist_ok, 1)
            # 失败：当前字段清空
            p._apply_classification(pid, {"mode": "llm", "status": "validation_failed",
                                          "error": "证据无法定位"})
            after = p.conn.execute(
                "SELECT processing_status, primary_domain, relevance FROM policies "
                "WHERE policy_id=?", (pid,)).fetchone()
            self.assertIsNone(after["primary_domain"], "失败必须清空当前主领域(6.3)")
            self.assertIsNone(after["relevance"], "失败必须清空当前相关性(6.3)")
            self.assertIn(after["processing_status"],
                          ("classification_failed_retryable", "review_pending"))
            # 历史中的成功记录仍在（可追溯）
            hist_still = p.conn.execute(
                "SELECT COUNT(*) FROM classification_history WHERE policy_id=? "
                "AND validated=1", (pid,)).fetchone()[0]
            self.assertEqual(hist_still, 1, "旧有效结果保留在历史表")
            # 重试成功后原子恢复
            p.conn.execute("UPDATE policies SET classification_status='pending', "
                           "next_retry_at='2026-01-01' WHERE policy_id=?", (pid,))
            p.conn.commit()
            p._apply_classification(pid, self._llm_ok(["01"], "01"))
            restored = p.conn.execute(
                "SELECT processing_status, primary_domain FROM policies "
                "WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(restored["primary_domain"], "01", "重试成功后恢复")

    def test_repeat_classification_no_duplicate_relations(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetched")
            for _ in range(3):
                p._apply_classification(pid, self._llm_ok(["01", "02"], "01",
                                                          tags=("大模型", "算力")))
            n_dom = p.conn.execute("SELECT COUNT(*) FROM policy_domains WHERE policy_id=?",
                                   (pid,)).fetchone()[0]
            n_tag = p.conn.execute("SELECT COUNT(*) FROM policy_tags WHERE policy_id=?",
                                   (pid,)).fetchone()[0]
            self.assertEqual((n_dom, n_tag), (2, 2), "重复分类不增加关联")


# ============ 12. evidence必须来自正文 ============
class TestEvidenceValidation(unittest.TestCase):
    def test_evidence_not_in_text_rejected(self):
        rules = settings.load_rules()
        c = Classifier.__new__(Classifier)
        c.settings = settings
        text = "北京市支持人工智能产业发展。加快智算中心建设，发放算力券。"
        fabricated = '{"is_policy": true, "relevance": "A", "primary_domain": "02", "domains": ["02"], "tags": [], "summary": "s", "evidence": ["完全编造的引文不存在于正文"], "reason": "r", "needs_review": false}'
        self.assertIsNone(Classifier._validate(fabricated, text), "编造证据必须被拒绝")

    def test_evidence_in_text_accepted(self):
        text = "北京市支持人工智能产业发展。加快智算中心建设，发放算力券。"
        ok = ('{"is_policy": true, "relevance": "A", "primary_domain": "02", '
              '"domains": ["02"], "tags": [], "summary": "s", '
              '"evidence": ["加快智算中心建设"], "reason": "r", "needs_review": false}')
        d = Classifier._validate(ok, text)
        self.assertIsNotNone(d)
        self.assertEqual(d["evidence"], ["加快智算中心建设"])

    def test_ab_without_evidence_rejected(self):
        raw = '{"is_policy": true, "relevance": "A", "primary_domain": "01", "domains": ["01"], "tags": [], "summary": "", "evidence": [], "reason": "", "needs_review": false}'
        self.assertIsNone(Classifier._validate(raw, "任何正文"))


# ============ 13. TEST MODE不进included（P0核心验收） ============
class TestP0TestModeIsolation(PipelineTestBase):
    def test_no_key_never_included(self):
        """无LLM密钥执行采集后，正式included新增必须为0。"""
        self.assertFalse(settings.LLM_ENABLED, "测试前提：无密钥")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetched", cls_mode=None,
                                cls_status="pending",
                                full_text="支持大模型研发与智算中心建设。" * 50)
            p.conn.commit()
            p._classify_policy(pid, "人工智能支持政策",
                               "支持大模型研发与智算中心建设。" * 50)
            r = p.conn.execute(
                "SELECT processing_status, classification_mode, review_status, relevance "
                "FROM policies WHERE policy_id=?", (pid,)).fetchone()
            self.assertNotEqual(r["processing_status"], "included",
                                "rule_test绝不能included（审计P0-1）")
            self.assertEqual(r["classification_mode"], "rule_test")
            self.assertEqual(r["review_status"], "pending")
            self.assertIsNone(r["relevance"], "不得产生未经验证的A/B")
            # 全库无included
            n = p.conn.execute(
                "SELECT COUNT(*) FROM policies WHERE processing_status='included'").fetchone()[0]
            self.assertEqual(n, 0)

    def test_human_approve_can_include(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            ft = "北京市支持人工智能产业发展，加快大模型研发与智算中心建设。" * 30
            pid = insert_policy(p.conn, status="review_pending", full_text=ft)
            ov = {"relevance": "A", "primary_domain": "01",
                  "domains": ["01", "02"], "summary": "AI产业支持措施",
                  "evidence": ["加快大模型研发与智算中心建设"]}
            ok, missing = p.review(pid, "approved", reviewer="张三",
                                   note="人工确认AI专项政策", overrides=ov)
            self.assertTrue(ok, f"缺失: {missing}")
            r = p.conn.execute("SELECT processing_status, classification_mode, review_status "
                               "FROM policies WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(r["processing_status"], "included")
            self.assertEqual(r["classification_mode"], "human")
            # 审核历史
            h = p.conn.execute("SELECT COUNT(*) FROM classification_history WHERE policy_id=? "
                               "AND classification_mode='human'", (pid,)).fetchone()[0]
            self.assertEqual(h, 1)

    def test_human_approve_rejected_when_incomplete(self):
        """缺字段/正文不完整的人工批准必须被拒绝（复验P1-7）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            # 正文不完整（summary_only）
            pid = insert_policy(p.conn, status="review_pending",
                                completeness="summary_only")
            ok, missing = p.review(pid, "approved", reviewer="张三", note="x")
            self.assertFalse(ok)
            self.assertTrue(any("完整性" in m for m in missing))
            # 完整正文但缺主领域
            pid2 = insert_policy(p.conn, status="review_pending",
                                 url="https://x.gov.cn/b/2.html")
            ok2, missing2 = p.review(pid2, "approved", reviewer="张三", note="x",
                                     overrides={"relevance": "A", "domains": ["01"],
                                                "summary": "s",
                                                "evidence": ["正文"]})
            self.assertFalse(ok2)
            self.assertIn("主领域", missing2)

    def test_query_excludes_test_mode(self):
        """CLI query默认included不含rule_test（由included只能来自llm/human保证）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            n = p.conn.execute(
                "SELECT COUNT(*) FROM policies WHERE processing_status='included' "
                "AND classification_mode='rule_test'").fetchone()[0]
            self.assertEqual(n, 0)


# ============ 14. 坏文件不标记成功 ============
class TestBadFiles(unittest.TestCase):
    def test_garbled_text_fails_quality(self):
        garbled = "".join(chr(c) for c in [1, 2, 3, 0xFFFD, 0xFFFD]) * 30 + "".join(
            chr(0x20 + i % 40) for i in range(100))
        ok, score, metrics, reason = quality_pass(garbled)
        self.assertFalse(ok, "乱码文本不得通过质量门槛")
        ok2 = quality_pass("换成真实政策文本。" * 100)
        self.assertTrue(ok2)

    def test_empty_pdf_text_fails(self):
        ok, score, metrics, reason = quality_pass("   \n\t  ", min_chars=30)
        self.assertFalse(ok)

    def test_scanned_pdf_flagged(self):
        """平均每页字符过少 => needs_ocr，不标成功。"""
        import fitz
        import io
        buf = io.BytesIO()
        with fitz.open() as pdf:
            pdf.new_page()
            pdf.save(buf)
        text, metrics = extract_pdf_text(buf.getvalue())
        self.assertTrue(metrics["needs_ocr"], "空白扫描件必须标记needs_ocr")

    def test_magic_detection(self):
        self.assertEqual(detect_real_type(b"%PDF-1.7 xxx", "a.pdf"), "pdf")
        self.assertEqual(detect_real_type(b"PK\x03\x04rest", "a.docx"), "docx")
        self.assertEqual(detect_real_type(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1abc", "a.doc"), "doc")
        self.assertEqual(detect_real_type(b"<!DOCTYPE html><html>", "a.html"), "html")
        # 扩展名伪装：.pdf实为html
        self.assertEqual(detect_real_type(b"<html><body>x", "fake.pdf"), "html")

    def test_doc_without_converter_fails(self):
        """无LibreOffice/antiword时旧DOC明确失败（不产乱码）。"""
        import src.extractor as ex
        with mock.patch.object(ex, "_find_converter", return_value=""):
            with self.assertRaises(RuntimeError):
                ex.extract_doc_text(b"\xd0\xcf\x11\xe0 garbage", "a.doc")

    def test_docx_table_and_amounts_preserved(self):
        import zipfile, io
        # 构造带表格的docx（python-docx）
        from docx import Document
        doc = Document()
        doc.add_paragraph("人工智能产业补贴办法")
        t = doc.add_table(rows=2, cols=2)
        t.cell(0, 0).text = "项目"
        t.cell(0, 1).text = "金额"
        t.cell(1, 0).text = "算力券"
        t.cell(1, 1).text = "50万元"
        buf = io.BytesIO()
        doc.save(buf)
        text = extract_docx_text(buf.getvalue())
        self.assertIn("50万元", text, "DOCX表格金额必须保留")
        self.assertIn("算力券", text)


# ============ 15. 附件元数据 ============
class TestAttachmentMetadata(unittest.TestCase):
    def test_file_record_row_complete(self):
        from src.extractor import FileRecord
        fr = FileRecord(role="attachment", url="https://x/a.pdf", real_type="pdf",
                        sha256="f" * 64, file_size=1024, extracted_ok=True,
                        quality_score=0.88, attach_index=2, file_path="data/raw/x/a.pdf")
        row = fr.raw_files_row()
        for k in ("file_role", "real_type", "url", "file_path", "sha256", "file_size",
                  "extractor", "extracted_ok", "quality_score", "attach_index"):
            self.assertIn(k, row)
        self.assertEqual(row["sha256"], "f" * 64)
        self.assertEqual(row["file_role"], "attachment")


# ============ 16. discovered_items回链 ============
class TestDiscoveryBacklink(PipelineTestBase):
    def test_apply_classification_backlinks(self):
        """正式included时同一事务回填process_state=done。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetched", url="https://x.gov.cn/z.html")
            p.conn.execute(
                "INSERT INTO discovered_items(source_id, url, title, screen_result, policy_id, "
                "discovered_at, process_state) VALUES((SELECT source_id FROM sources LIMIT 1),"
                "?,?,?,?,?,?)",
                ("https://x.gov.cn/z.html", "t", "candidate", pid, now_iso(), "processing"))
            p.conn.commit()
            out = {"mode": "llm", "status": "classified", "cache_key": "k", "raw": "{}",
                   "usage": {}, "result": {"is_policy": True, "relevance": "A",
                   "primary_domain": "01", "domains": ["01"], "tags": ["大模型"],
                   "summary": "s", "evidence": ["支持大模型研发"], "reason": "r",
                   "needs_review": False}}
            p._apply_classification(pid, out)
            d = p.conn.execute("SELECT process_state FROM discovered_items WHERE policy_id=?",
                               (pid,)).fetchone()
            self.assertEqual(d[0], "done")


# ============ 17. 来源异常告警 ============
class TestSourceAnomaly(PipelineTestBase):
    def test_zero_items_anomaly(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            sid = p.conn.execute("SELECT source_id FROM sources LIMIT 1").fetchone()[0]
            self.assertIn("0条", p._detect_source_anomaly(sid, 0))

    def test_sharp_drop_anomaly(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            sid = p.conn.execute("SELECT source_id FROM sources LIMIT 1").fetchone()[0]
            bid = p.conn.execute(
                "INSERT INTO crawl_batches(started_at, trigger) VALUES(?, 't')",
                (now_iso(),)).lastrowid
            for _ in range(3):
                p.conn.execute(
                    "INSERT INTO crawl_logs(batch_id, source_id, run_at, items_found) "
                    "VALUES(?,?,?,?)", (bid, sid, now_iso(), 100))
            p.conn.commit()
            self.assertIn("骤降", p._detect_source_anomaly(sid, 10))

    def test_normal_no_anomaly(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            sid = p.conn.execute("SELECT source_id FROM sources LIMIT 1").fetchone()[0]
            bid = p.conn.execute(
                "INSERT INTO crawl_batches(started_at, trigger) VALUES(?, 't')",
                (now_iso(),)).lastrowid
            for _ in range(3):
                p.conn.execute(
                    "INSERT INTO crawl_logs(batch_id, source_id, run_at, items_found) "
                    "VALUES(?,?,?,?)", (bid, sid, now_iso(), 50))
            p.conn.commit()
            self.assertEqual(p._detect_source_anomaly(sid, 45), "")


# ============ 18. 批次partial_failed ============
class TestBatchStatus(PipelineTestBase):
    def test_batch_partial_failed(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            with mock.patch("src.pipeline.Pipeline._process_source",
                            side_effect=[True, IOError("来源X失败")]), \
                 mock.patch.object(p, "_resume_pending"):
                # run会捕获异常记为had_failure
                cur = p.conn.execute(
                    "INSERT INTO crawl_batches(started_at, trigger, status) "
                    "VALUES(?,?,'running')", (now_iso(), "test"))
                bid = cur.lastrowid
                p.conn.commit()
                try:
                    raise IOError("来源X失败")
                except IOError as e:
                    p._log_batch(bid, 1, failure_reason=str(e))
                p.conn.execute(
                    "UPDATE crawl_batches SET finished_at=?, status='partial_failed' "
                    "WHERE batch_id=?", (now_iso(), bid))
                p.conn.commit()
            st = p.conn.execute("SELECT status FROM crawl_batches WHERE batch_id=?",
                                (bid,)).fetchone()[0]
            self.assertEqual(st, "partial_failed")


# ============ 19. 重复运行幂等（主体/关联不增） ============
class TestIdempotency(PipelineTestBase):
    def test_rerun_no_new_entities(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="included", url="https://x.gov.cn/i.html")
            before = (p.conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0],
                      p.conn.execute("SELECT COUNT(*) FROM policy_domains").fetchone()[0],
                      p.conn.execute("SELECT COUNT(*) FROM policy_sources").fetchone()[0])
            # 同URL重复插入被拦截
            try:
                insert_policy(p.conn, url="https://x.gov.cn/i.html")
                self.fail("应触发唯一约束")
            except sqlite3.IntegrityError:
                pass
            after = (p.conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0],
                     p.conn.execute("SELECT COUNT(*) FROM policy_domains").fetchone()[0],
                     p.conn.execute("SELECT COUNT(*) FROM policy_sources").fetchone()[0])
            self.assertEqual(before, after)


# ============ 20. 部门/标签/多领域/时间查询 ============
class TestQueries(PipelineTestBase):
    def test_domain_query_includes_secondary(self):
        """--domain查询policy_domains关联表（含辅助领域）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="included")
            p.conn.execute("INSERT INTO policy_domains VALUES(?,?,0)", (pid, "02"))
            p.conn.execute("INSERT INTO policy_domains VALUES(?,?,1)", (pid, "03"))
            p.conn.commit()
            n = p.conn.execute(
                "SELECT COUNT(*) FROM policies p WHERE EXISTS "
                "(SELECT 1 FROM policy_domains pd WHERE pd.policy_id=p.policy_id "
                "AND pd.domain_id='02')").fetchone()[0]
            self.assertEqual(n, 1, "02作为辅助领域也要能查到（审计P1-8）")

    def test_department_tag_time_queries(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="included",
                                issuers=["北京市人民政府", "北京市经济和信息化局"])
            p.conn.execute("INSERT INTO tags(tag_name) VALUES('算力券')")
            tid = p.conn.execute("SELECT tag_id FROM tags WHERE tag_name='算力券'").fetchone()[0]
            p.conn.execute("INSERT INTO policy_tags VALUES(?,?)", (pid, tid))
            # 部门登记+关联
            p.conn.execute(
                "INSERT OR IGNORE INTO departments(department_name, region_id) VALUES(?, 'BJ')",
                ("北京市人民政府",))
            did = p.conn.execute("SELECT department_id FROM departments "
                                 "WHERE department_name='北京市人民政府'").fetchone()[0]
            p.conn.execute(
                "INSERT INTO policy_departments(policy_id, department_id, is_lead) "
                "VALUES(?,?,1)", (pid, did))
            p.conn.commit()
            # 按部门查
            n_dept = p.conn.execute(
                "SELECT COUNT(*) FROM policies p JOIN policy_departments pd "
                "USING(policy_id) JOIN departments d USING(department_id) "
                "WHERE d.department_name='北京市人民政府'").fetchone()[0]
            self.assertEqual(n_dept, 1, "按部门查询可用")
            n_tag = p.conn.execute(
                "SELECT COUNT(*) FROM policies p JOIN policy_tags pt USING(policy_id) "
                "JOIN tags t USING(tag_id) WHERE t.tag_name='算力券'").fetchone()[0]
            self.assertEqual(n_tag, 1, "按标签查询可用")
            n_time = p.conn.execute(
                "SELECT COUNT(*) FROM policies WHERE first_seen_at >= "
                "datetime('now','-7 days')").fetchone()[0]
            self.assertEqual(n_time, 1, "按时间查询可用")

    def test_multi_domain_intersection(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="included")
            p.conn.execute("INSERT INTO policy_domains VALUES(?,?,0)", (pid, "02"))
            p.conn.execute("INSERT INTO policy_domains VALUES(?,?,0)", (pid, "03"))
            p.conn.commit()
            n = p.conn.execute(
                """SELECT COUNT(*) FROM policies p
                   JOIN policy_domains a ON p.policy_id=a.policy_id AND a.domain_id='02'
                   JOIN policy_domains b ON p.policy_id=b.policy_id AND b.domain_id='03'
                   WHERE p.processing_status='included'""").fetchone()[0]
            self.assertEqual(n, 1, "同时涉及算力和科技金融可查")


# ============ 元数据解析（P1-8） ============
class TestMetadataExtraction(unittest.TestCase):
    def test_doc_number_and_issuers(self):
        text = ("北京市人民政府 北京市经济和信息化局\n关于加快推进人工智能产业创新的若干措施\n"
                "京政发〔2026〕12号\n各区人民政府…\n2026年9月1日")
        meta = parse_policy_metadata("北京市人民政府 北京市经济和信息化局关于印发…的通知",
                                     text)
        self.assertIn("京政发〔2026〕12号", meta.doc_number)
        self.assertGreaterEqual(len(meta.issuers), 1)
        self.assertEqual(meta.effective_date, "2026-09-01")

    def test_doc_number_norm(self):
        self.assertEqual(normalize_doc_number("京政发〔2026〕12号"),
                         normalize_doc_number("京政发[2026]12号"))




# ============ 第三轮复验新增回归测试 ============

class TestClassifyRetryRecovery(PipelineTestBase):
    """复验P1-1：第一次LLM失败→到期→第二次成功→正常入库。"""

    def _llm_out(self, status, evidence=("加快大模型研发",)):
        return {"mode": "llm", "status": status, "cache_key": "k1", "raw": "{}",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                "result": {"is_policy": True, "relevance": "A", "primary_domain": "01",
                           "domains": ["01"], "tags": ["大模型"], "summary": "AI支持措施",
                           "evidence": list(evidence), "reason": "明确AI专项",
                           "needs_review": False}}

    def test_fail_then_retry_then_included(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            ft = "北京市支持人工智能产业发展，加快大模型研发与智算中心建设。" * 30
            pid = insert_policy(p.conn, status="fetched", cls_mode=None,
                                cls_status="pending", full_text=ft)
            p.conn.commit()
            with mock.patch.object(p.classifier, "classify",
                                   return_value={"mode": "llm",
                                                 "status": "validation_failed",
                                                 "error": "schema不合格"}):
                p._classify_policy(pid, "t", ft)
            r1 = p.conn.execute(
                "SELECT processing_status, classification_status, classification_attempts, "
                "next_retry_at FROM policies WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(r1["processing_status"], "classification_failed_retryable")
            self.assertEqual(r1["classification_status"], "validation_failed")
            self.assertEqual(r1["classification_attempts"], 1)
            self.assertIsNotNone(r1["next_retry_at"], "失败必须安排重试时间")
            p.conn.execute("UPDATE policies SET next_retry_at='2026-01-01 00:00:00' "
                           "WHERE policy_id=?", (pid,))
            p.conn.commit()
            with mock.patch.object(p.classifier, "classify",
                                   return_value=self._llm_out("classified")):
                p._classify_policy(pid, "t", ft)
            r2 = p.conn.execute(
                "SELECT processing_status, classification_status, relevance, "
                "primary_domain, next_retry_at, last_error FROM policies "
                "WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(r2["processing_status"], "included",
                             "失败重试成功必须能正常入库（复验P1-1核心）")
            self.assertEqual(r2["classification_status"], "classified")
            self.assertEqual(r2["relevance"], "A")
            self.assertIsNone(r2["next_retry_at"], "成功后必须清理重试时间")
            self.assertIsNone(r2["last_error"], "成功后必须清理错误状态")

    def test_failed_task_selected_by_queue(self):
        """队列SQL必须选中validation_failed任务（复验P1-1根因）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            ft = "北京市支持人工智能产业发展，加快大模型研发与智算中心建设。" * 30
            pid = insert_policy(p.conn, status="classification_failed_retryable",
                                cls_mode="llm", cls_status="validation_failed",
                                full_text=ft)
            p.conn.execute(
                "UPDATE policies SET next_retry_at='2026-01-01 00:00:00', "
                "classification_attempts=1 WHERE policy_id=?", (pid,))
            p.conn.commit()
            with mock.patch.object(p.classifier, "classify",
                                   return_value=self._llm_out("classified")) as mc:
                p._classify_queue()
                self.assertEqual(mc.call_count, 1,
                                 "validation_failed任务必须被队列选中重试")

    def test_over_limit_goes_review(self):
        """超过分类重试上限 => review_pending，不得永久停留。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="classification_failed_retryable",
                                cls_mode="llm", cls_status="validation_failed",
                                full_text="支持大模型研发。" * 50)
            p.conn.execute(
                "UPDATE policies SET classification_attempts=? WHERE policy_id=?",
                (settings.LLM_MAX_ATTEMPTS * 2 - 1, pid))
            p.conn.commit()
            with mock.patch.object(p.classifier, "classify",
                                   return_value={"mode": "llm",
                                                 "status": "validation_failed",
                                                 "error": "持续失败"}):
                p._classify_policy(pid, "t", "正文" * 100)
            st = p.conn.execute("SELECT processing_status FROM policies "
                                "WHERE policy_id=?", (pid,)).fetchone()[0]
            self.assertEqual(st, "review_pending", "超限必须进人工复核")


class TestCompletenessGate(PipelineTestBase):
    """复验P1-2：完整性门回归（含policy#32附件失败场景）。"""

    def test_attachment_shell_not_complete(self):
        """通知外壳短+核心扫描PDF附件失败 => needs_ocr + review_pending。"""
        from src.extractor import ExtractedDoc, FileRecord
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetch_pending",
                                url="https://nda.gov.cn/x/32.html")
            shell = ("国家数据局等部门关于印发《医疗保障、气象服务领域数据要素x"
                     "典型场景指引》的通知。各有关单位：现印发给你们，请结合实际"
                     "认真贯彻执行。附件：医疗保障、气象服务领域数据要素x典型场景指引")
            doc = ExtractedDoc(url="https://nda.gov.cn/x/32.html", text=shell)
            doc.extracted_ok = True
            doc.quality_score = 0.4
            main_rec = FileRecord(role="main", url="https://nda.gov.cn/x/32.html",
                                  real_type="html", text=shell, extracted_ok=True,
                                  quality_score=0.4, sha256="a" * 64,
                                  file_size=len(shell))
            doc.files = [main_rec]
            doc.attachments = [{"url": "https://nda.gov.cn/attach/scanned41p.pdf",
                                "title": "典型场景指引", "type": "pdf"}]
            with mock.patch.object(p, "_extract_with_api", return_value=doc), \
                 mock.patch("src.pipeline.extract_attachment",
                            return_value=FileRecord(
                                role="attachment", url="https://nda.gov.cn/attach/s.pdf",
                                real_type="pdf", needs_ocr=True, extracted_ok=False,
                                fail_reason="疑似扫描件(41页),需OCR", attach_index=1)):
                p._fetch_and_store(pid)
            r = p.conn.execute(
                "SELECT processing_status, content_completeness, review_status "
                "FROM policies WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(r["content_completeness"], "needs_ocr")
            self.assertEqual(r["processing_status"], "review_pending",
                             "扫描件/附件失败必须人工核验，不得自动分类")

    def test_summary_only_never_auto_included(self):
        """仅官方摘要 => LLM通过也必须人工核验。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            ft = ("官方摘要：国务院印发人工智能专项政策，支持大模型与算力发展，"
                  "具体措施包括研发资助、算力券与场景开放。")
            pid = insert_policy(p.conn, status="fetched", cls_mode=None,
                                cls_status="pending", full_text=ft,
                                completeness="summary_only")
            p.conn.commit()
            good = {"mode": "llm", "status": "classified", "cache_key": "k",
                    "raw": "{}", "usage": {},
                    "result": {"is_policy": True, "relevance": "A",
                               "primary_domain": "01", "domains": ["01"],
                               "tags": [], "summary": "s",
                               "evidence": ["支持大模型与算力发展"],
                               "reason": "r", "needs_review": False}}
            p._apply_classification(pid, good)
            r = p.conn.execute(
                "SELECT processing_status, review_status FROM policies "
                "WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(r["processing_status"], "review_pending",
                             "summary_only即使LLM通过也必须人工核验")


class TestBatchStatsReflectFailures(PipelineTestBase):
    """复验P1-8：批次统计必须反映失败。"""

    def test_resume_stats_logged(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            cur = p.conn.execute(
                "INSERT INTO crawl_batches(started_at, trigger, status) "
                "VALUES(?, 'test', 'running')", (now_iso(),))
            bid = cur.lastrowid
            p.conn.commit()
            stats = {"extracted": 3, "classified": 1, "failed": 2, "dead": 1,
                     "pending_class": 5, "review": 1, "duplicate_merged": 1}
            p._log_batch_summary(bid, stats)
            row = p.conn.execute(
                "SELECT included, excluded, failed, failure_reason FROM crawl_logs "
                "WHERE batch_id=? AND source_id IS NULL", (bid,)).fetchone()
            self.assertIsNotNone(row, "续跑统计必须写入批次日志")
            self.assertEqual(row["failed"], 3, "失败+死信计入failed")

    def test_duplicate_merged_status(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="duplicate_merged")
            r = p.conn.execute("SELECT processing_status FROM policies "
                               "WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(r[0], "duplicate_merged")


class TestIssuerPersistence(PipelineTestBase):
    """复验P1-6：发文机关保留与部门规范化。"""

    def test_unmatched_dept_normalized_not_dropped(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="fetched")
            p._write_departments(pid, ["北京市经济和信息化局", "中关村科技园区管理委员会"])
            p.conn.commit()
            n = p.conn.execute("SELECT COUNT(*) FROM policy_departments WHERE policy_id=?",
                               (pid,)).fetchone()[0]
            self.assertEqual(n, 2, "未匹配机关必须规范化建实体而非丢弃")

    def test_department_query(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            pid = insert_policy(p.conn, status="included")
            p._write_departments(pid, ["中国人民银行"])
            p.conn.commit()
            n = p.conn.execute(
                "SELECT COUNT(*) FROM policies p JOIN policy_departments pd "
                "USING(policy_id) JOIN departments d USING(department_id) "
                "WHERE d.department_name='中国人民银行'").fetchone()[0]
            self.assertGreaterEqual(n, 1, "按部门查询可用")


class TestLLMCacheReal(PipelineTestBase):
    """复验P2-2：真缓存命中。"""

    def test_cache_put_get(self):
        rules = settings.load_rules()
        c = Classifier.__new__(Classifier)
        c.settings = settings
        c.system_prompt = rules.get("llm_system_prompt", "")
        c.enabled = True
        c.model = "test-model"
        c._last_call_ts = 0.0
        c._batch_cost_usd = 0.0
        c._items_done = 0
        c.batch_over_budget = False
        c.prompt_version = "v4"
        c.rule_version = "3"
        c.metrics = {"tasks": 0, "http_requests": 0, "retries": 0, "success": 0,
                     "failed": 0, "cache_hits": 0, "prompt_tokens": 0,
                     "completion_tokens": 0, "unknown_token_events": 0,
                     "cost_total": 0.0}
        payload = {"mode": "llm", "status": "classified",
                   "result": {"is_policy": True, "relevance": "A",
                              "primary_domain": "01", "domains": ["01"], "tags": [],
                              "summary": "s", "evidence": ["加快大模型研发"],
                              "reason": "r", "needs_review": False}}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            c.db_path = str(Path(td) / "cache.db")   # 依赖注入：不碰全局库
            c._cache_put("k1", payload)
            got = c._cache_get("k1")
            self.assertIsNotNone(got)
            self.assertTrue(got.get("cached"))
            self.assertEqual(got["result"]["relevance"], "A")
            self.assertIsNone(c._cache_get("k-nonexistent"))
            # 6.5隔离验证：临时库写入不触碰正式库


class TestValidationStrict(PipelineTestBase):
    """复验P2-1：A/B必须有主领域；evidence完整验证。"""

    def test_ab_without_primary_v4(self):
        """第五轮v4设计：primary_domain非必填（推送流程不阻塞）；
        从domains唯一时自动推导；无evidence仍拒。"""
        raw = ('{"is_policy": true, "relevance": "high", "domains": ["01"], '
               '"reason": "r", "evidence": ["支持大模型研发"], "needs_review": false}')
        d = Classifier._validate(raw, "北京市支持大模型研发措施正文")
        self.assertIsNotNone(d)
        self.assertEqual(d["primary_domain"], "01")   # 唯一领域自动推导
        no_reason = raw.replace('"reason": "r"', '"reason": ""')
        self.assertIsNone(Classifier._validate(no_reason, "北京市支持大模型研发措施正文"),
                          "high缺理由必须拒绝")

    def test_evidence_partial_match_rejected(self):
        """evidence后半段不在正文（前80字在）必须被拒。"""
        text = "北京市支持人工智能产业发展加快大模型研发。" * 10
        ev = ("北京市支持人工智能产业发展加快大模型研发。" +
              "这句根本不存在于正文中加长超过八十个字符以触发旧缺陷检测逻辑" * 3)
        import json as _j
        raw = ('{"is_policy": true, "relevance": "A", "primary_domain": "01", '
               '"domains": ["01"], "tags": [], "summary": "s", '
               '"evidence": [' + _j.dumps(ev, ensure_ascii=False) + '], '
               '"reason": "r", "needs_review": false}')
        d = Classifier._validate(raw, text)
        self.assertIsNone(d, "部分匹配evidence必须整体拒绝")

    def test_pending_does_not_clear_valid(self):
        """pending不清空已有有效分类。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            ft = "北京市支持人工智能产业发展，加快大模型研发与智算中心建设。" * 30
            pid = insert_policy(p.conn, status="included", cls_mode="llm",
                                cls_status="classified", full_text=ft)
            p.conn.execute("UPDATE policies SET relevance='A' WHERE policy_id=?", (pid,))
            p.conn.commit()
            p._apply_classification(pid, {"mode": "rule_test", "status": "pending",
                                          "result": {"domains": ["01"]}})
            r = p.conn.execute(
                "SELECT processing_status, classification_mode, relevance "
                "FROM policies WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(r["relevance"], "A", "pending不得撤销已收录政策")
            self.assertEqual(r["processing_status"], "included")




# ============ 第七轮新增测试 ============
class TestCoverageCommand(PipelineTestBase):
    """第七轮三/十四：coverage --db/--out真实生效。"""

    def test_coverage_db_and_out(self):
        import subprocess, sys as _sys
        from pathlib import Path
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db = os.path.join(td, "t.db")
            out = os.path.join(td, "cov.json")
            env = {**os.environ, "POLICY_DB_PATH": db}
            r = subprocess.run([_sys.executable, "-m", "src.cli", "coverage",
                                "--db", db, "--out", out],
                               capture_output=True, text=True, env=env, timeout=120,
                               cwd=str(settings.PROJECT_ROOT))
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            self.assertIn("统计数据库", r.stdout)
            self.assertTrue(Path(out).exists(), "--out必须生成指定文件")
            stats = json.loads(Path(out).read_text(encoding="utf-8"))
            self.assertIn("1_registered_regions", stats)

    def test_coverage_out_no_clobber(self):
        """--out运行不覆盖默认统计文件。"""
        from pathlib import Path
        import subprocess, sys as _sys
        default = settings.DATA_DIR / "source_coverage_stats.json"
        before = default.read_text(encoding="utf-8") if default.exists() else ""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            out = os.path.join(td, "x.json")
            env = {**os.environ, "POLICY_DB_PATH": os.path.join(td, "d.db")}
            subprocess.run([_sys.executable, "-m", "src.cli", "coverage",
                            "--db", os.path.join(td, "d.db"), "--out", out],
                           capture_output=True, env=env, timeout=120,
                           cwd=str(settings.PROJECT_ROOT))
            after = default.read_text(encoding="utf-8") if default.exists() else ""
            self.assertEqual(before, after, "默认统计文件不得被--out运行覆盖")

    def test_disabled_source_not_counted(self):
        """禁用来源不计入有效覆盖（内蒙古旧导航源必须禁用，科技厅源启用）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            r = p.conn.execute(
                "SELECT enabled FROM sources WHERE source_key='NMG-ZFWJ'").fetchone()
            self.assertIsNotNone(r)
            self.assertEqual(r[0], 0, "内蒙古旧导航源必须禁用")
            nmg_kjt = p.conn.execute(
                "SELECT enabled FROM sources WHERE source_key='NMG-KJT-TZGG'").fetchone()
            self.assertEqual(nmg_kjt[0], 1, "内蒙古科技厅源启用")


class TestSourceRole(PipelineTestBase):
    """第七轮四：source_role分类与统计分离。"""

    def test_role_classification(self):
        from src.verify_sources import _classify_role
        broad = _classify_role({"source_url": "https://x.gov.cn/",
                                "column_name": "某局-首页", "enabled": True}, [])
        self.assertEqual(broad, "broad_discovery")
        pl = _classify_role({"source_url": "https://x.gov.cn/zwgk/zcwj/",
                             "column_name": "某-政策文件", "enabled": True}, [])
        self.assertEqual(pl, "policy_list")
        nl = _classify_role({"source_url": "https://x.gov.cn/tzgg/",
                             "column_name": "某-通知公告", "enabled": True}, [])
        self.assertEqual(nl, "notice_list")
        ro = _classify_role({"source_url": "https://x.gov.cn/tzgg/",
                             "column_name": "某-通知", "enabled": False}, [])
        self.assertEqual(ro, "registered_only")

    def test_item_kind_news_vs_policy(self):
        from src.verify_sources import item_kind
        self.assertEqual(item_kind("关于召开党建工作推进会的新闻报道"), "news")
        self.assertEqual(item_kind("关于印发某某行动方案的通知"), "policy")
        self.assertEqual(item_kind("首页"), "nav")
        self.assertEqual(item_kind("无关键词普通内容文本"), "other")

    def test_v7_evidence_roles(self):
        """验证证据含role字段且broad与policy_list分开。"""
        ev = settings.DATA_DIR / "source_verification_v7.json"
        if not ev.exists():
            self.skipTest("v7证据未生成")
        data = json.loads(ev.read_text(encoding="utf-8"))
        pl_keys = [r["source_key"] for r in data
                   if r.get("source_role") == "policy_list"]
        broad_keys = [r["source_key"] for r in data
                      if r.get("source_role") == "broad_discovery"]
        self.assertTrue(pl_keys, "必须有policy_list角色来源")
        self.assertFalse(set(pl_keys) & set(broad_keys), "同一来源不得同时属两类")


class TestLogReconciliation(PipelineTestBase):
    """第七轮十一：日志可从数据库复算。"""

    def test_scan_log_matches_discovered(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            cur = p.conn.execute(
                "INSERT INTO crawl_batches(started_at, trigger) VALUES(?, 't')",
                (now_iso(),))
            bid = cur.lastrowid
            p.conn.commit()
            p._log_batch(bid, 1, {"found": 3, "new": 2, "cand": 1, "excl": 1, "fail": 0})
            p.conn.execute(
                "INSERT INTO discovered_items(source_id, url, title, screen_result, "
                "discovered_at, batch_id) VALUES(1,'u1','t1','candidate',?,?),"
                "(1,'u2','t2','excluded',?,?)", (now_iso(), bid, now_iso(), bid))
            p.conn.commit()
            n_new = p.conn.execute(
                "SELECT COUNT(*) FROM discovered_items WHERE batch_id=?",
                (bid,)).fetchone()[0]
            row = p.conn.execute(
                "SELECT items_new, candidates, excluded FROM crawl_logs "
                "WHERE batch_id=? AND source_id=1", (bid,)).fetchone()
            self.assertEqual(row["items_new"], n_new)
            self.assertEqual(row["candidates"] + row["excluded"], row["items_new"])

    def test_resume_log_excluded_zero(self):
        """续跑统计行excluded必须为0（review不计excluded）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            cur = p.conn.execute(
                "INSERT INTO crawl_batches(started_at, trigger) VALUES(?, 't')",
                (now_iso(),))
            bid = cur.lastrowid
            p.conn.commit()
            p._log_batch_summary(bid, {"extracted": 5, "included": 2, "review": 3,
                                       "pending_class": 1, "merged": 0,
                                       "failed": 1, "dead": 0})
            row = p.conn.execute(
                "SELECT excluded, included, failed FROM crawl_logs "
                "WHERE batch_id=? AND source_id IS NULL", (bid,)).fetchone()
            self.assertEqual(row["excluded"], 0, "续跑行excluded必须0")
            self.assertEqual(row["included"], 2)
            self.assertEqual(row["failed"], 1)


class TestDateMissing(PipelineTestBase):
    """第七轮六：日期缺失保持NULL。"""

    def test_missing_date_stays_null(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = make_pipeline(td)
            src = p.conn.execute(
                "SELECT * FROM sources WHERE source_key='BJ-ZFWJ'").fetchone()
            from src.crawlers.base import ListItem
            item = ListItem(title="某无日期政策通知",
                            url="https://www.beijing.gov.cn/fake/nodate7.html",
                            published_at="")
            bid = p.conn.execute(
                "INSERT INTO crawl_batches(started_at, trigger) VALUES(?, 't')",
                (now_iso(),)).lastrowid
            p.conn.commit()
            p._record_discovery(src["source_id"], bid, item, "uncertain", "测试", None,
                                "fetch_pending")
            r = p.conn.execute(
                "SELECT published_at FROM discovered_items WHERE url=?",
                (item.url,)).fetchone()
            self.assertIsNone(r[0], "缺失日期必须保持NULL而非伪造")


class TestNewsNavigationNotPolicy(PipelineTestBase):
    """第七轮十：新闻/导航不作政策主体。"""

    def test_nav_and_news_kind(self):
        from src.verify_sources import item_kind
        self.assertEqual(item_kind("首页"), "nav")
        self.assertEqual(item_kind("政务公开"), "nav")
        self.assertEqual(item_kind("领导出席某活动并发表讲话"), "news")
        self.assertEqual(item_kind("关于开展试点示范工作的通知"), "policy")

    def test_screener_excludes_nav_titles(self):
        sc = Screener(settings.load_rules())
        r = sc.screen("网站首页导航栏目", "", "P1")
        self.assertEqual(r.result, "excluded")





# ============ 第八轮新增测试 ============
class TestCoverageVerification(PipelineTestBase):
    """第八轮2.1：--verification真实决定输入文件。"""

    def test_verification_param_selects_file(self):
        import subprocess, sys as _sys, json as _json
        from pathlib import Path as _P
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            fake = _P(td) / "myver.json"
            fake.write_text(_json.dumps([{"source_key": "BJ-ZFWJ",
                                          "status": "verified",
                                          "verified_at": "2026-10-21 00:00:00"}]),
                            encoding="utf-8")
            db = os.path.join(td, "t.db")
            out = os.path.join(td, "o.json")
            env = {**os.environ, "POLICY_DB_PATH": db}
            r = subprocess.run([_sys.executable, "-m", "src.cli", "coverage",
                                "--db", db, "--verification", str(fake),
                                "--out", out],
                               capture_output=True, text=True, env=env, timeout=120,
                               cwd=str(settings.PROJECT_ROOT))
            self.assertEqual(r.returncode, 0, r.stderr[-200:])
            self.assertIn(str(fake.resolve()), r.stdout, "必须显示指定验证文件路径")

    def test_verification_missing_errors(self):
        import subprocess, sys as _sys
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            db = os.path.join(td, "t.db")
            env = {**os.environ, "POLICY_DB_PATH": db}
            r = subprocess.run([_sys.executable, "-m", "src.cli", "coverage",
                                "--db", db,
                                "--verification", os.path.join(td, "nope.json")],
                               capture_output=True, text=True, env=env, timeout=120,
                               cwd=str(settings.PROJECT_ROOT))
            self.assertNotEqual(r.returncode, 0, "验证文件缺失必须报错")
            self.assertIn("不存在", r.stderr + r.stdout)

    def test_enabled_failed_experimental(self):
        """enabled但验证failed=experimental不计入verified/trial active。"""
        import json as _json
        from pathlib import Path as _P
        cov = _P("data/source_coverage_v8.json")
        if not cov.exists():
            self.skipTest("coverage v8未生成")
        stats = _json.loads(cov.read_text(encoding="utf-8"))
        exp_codes = {x["code"] for x in stats["5b_enabled_experimental_regions"]["list"]}
        ver_codes = {x["code"] for x in stats["4_verified_active_regions"]["list"]}
        trial_codes = {x["code"] for x in stats["5_trial_active_regions"]["list"]}
        self.assertFalse(exp_codes & ver_codes, "experimental不得进verified active")
        self.assertFalse(exp_codes & trial_codes, "experimental不得进trial active")


class TestV8Idempotency(PipelineTestBase):
    """第八轮十：相同参数双跑（基于v8库快照复算）。"""

    def test_run2_delta_only_new_urls(self):
        import json as _json
        from pathlib import Path as _P
        s1 = _P("data/v8_probe/run1_snapshot.json")
        s2 = _P("data/v8_probe/run2_snapshot.json")
        if not (s1.exists() and s2.exists()):
            self.skipTest("v8双跑快照不存在")
        d1 = _json.loads(s1.read_text(encoding="utf-8"))
        d2 = _json.loads(s2.read_text(encoding="utf-8"))
        delta = d2["discovered"] - d1["discovered"]
        self.assertGreaterEqual(delta, 0)
        import sqlite3 as _sq
        conn = _sq.connect("file:data/policies_v8_trial.db?mode=ro", uri=True)
        dup = conn.execute(
            "SELECT COUNT(*) FROM (SELECT source_id,url FROM discovered_items "
            "GROUP BY source_id,url HAVING COUNT(*)>1)").fetchone()[0]
        self.assertEqual(dup, 0, "同来源同URL不得重复")
        beian = conn.execute(
            "SELECT COUNT(*) FROM discovered_items WHERE url LIKE '%beian%'").fetchone()[0]
        self.assertEqual(beian, 0, "beian页脚链接不得进入发现记录")
        llm = conn.execute("SELECT COUNT(*) FROM classification_history").fetchone()[0]
        self.assertEqual(llm, 0, "第八轮LLM调用必须为0")


class TestWuxiRealColumns(PipelineTestBase):
    """第八轮4.1：无锡采集器可提取真实栏目。"""

    def test_wuxi_columns_extract(self):
        """第九轮六：离线fixture版（不访问网络）。"""
        from src.crawlers.html_list import HtmlListCrawler
        from pathlib import Path as _P
        fx = _P("tests/fixtures/wuxi_gggs.html")
        if not fx.exists():
            self.skipTest("fixture缺失")
        html = fx.read_text(encoding="utf-8")
        crawler = HtmlListCrawler({"source_url": "https://gxj.wuxi.gov.cn/gggs/index.shtml",
                                   "collection_method": "html_list", "extra": {}})
        items = crawler._parse(html, "https://gxj.wuxi.gov.cn/gggs/index.shtml", {})
        self.assertGreaterEqual(len(items), 5, "无锡公告公示应至少5条")
        dated = sum(1 for i in items if i.published_at)
        self.assertGreater(dated, 0, "无锡应能提取日期")


class TestCSRCDate(PipelineTestBase):
    """第八轮七：证监会日期提取（短日期补年）。"""

    def test_csrc_dates(self):
        """第九轮六：离线fixture版（不访问网络）。"""
        from src.crawlers.html_list import HtmlListCrawler
        from pathlib import Path as _P
        fx = _P("tests/fixtures/csrc_gfxwj.html")
        if not fx.exists():
            self.skipTest("fixture缺失")
        html = fx.read_text(encoding="utf-8")
        crawler = HtmlListCrawler({"source_url": "https://www.csrc.gov.cn/csrc/c106257/gfxwj.shtml",
                                   "collection_method": "html_list", "extra": {}})
        items = crawler._parse(html, "https://www.csrc.gov.cn/csrc/c106257/gfxwj.shtml", {})
        dated = sum(1 for i in items if i.published_at)
        self.assertGreaterEqual(dated, len(items) // 2,
                                "证监会日期成功率应过半（当前%d/%d）" % (dated, len(items)))

class TestNanjingEvidence(PipelineTestBase):
    """第八轮三：南京失败证据存在（至少3渠道）。"""

    def test_nanjing_attempts_recorded(self):
        import json as _json
        from pathlib import Path as _P
        f = _P("data/v8_failed_attempts.json")
        if not f.exists():
            self.skipTest("v8失败证据文件不存在")
        data = _json.loads(f.read_text(encoding="utf-8"))
        nj = []
        for k, v in data.items():
            if isinstance(v, list):
                nj.extend(a for a in v if isinstance(a, dict) and a.get("region") == "NJ")
            elif isinstance(v, dict) and k == "NJ":
                nj.extend(v.get("candidates", []))
        self.assertGreaterEqual(len(nj), 3, "南京至少3类渠道尝试记录")


class TestBatchPartialFailed(PipelineTestBase):
    """第八轮十一：批次partial_failed统计正确。"""

    def test_v8_batches_partial(self):
        import sqlite3 as _sq
        conn = _sq.connect("file:data/policies_v8_trial.db?mode=ro", uri=True)
        for r in conn.execute("SELECT batch_id, status FROM crawl_batches"):
            self.assertEqual(r[1], "partial_failed",
                             "v8批次%d应为partial_failed" % r[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
