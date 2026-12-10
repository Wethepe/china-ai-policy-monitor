# -*- coding: utf-8 -*-
"""第十一轮四：HTTPS回退正式测试（离线mock）。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, ".")
os.environ.pop("LLM_API_KEY", None)

from unittest import mock

from src.extractor import ExtractedDoc, FileRecord
from src.pipeline import Pipeline


class TestHTTPSFallback(unittest.TestCase):
    def test_http_shell_rescued_by_https(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = Pipeline(db_path=os.path.join(td, "t.db"))
            sid = p.conn.execute("SELECT source_id FROM sources LIMIT 1").fetchone()[0]
            pid = p.conn.execute(
                "INSERT INTO policies(title, region_id, administrative_level, canonical_url, "
                "title_norm, full_text, processing_status, first_seen_at, created_at, updated_at) "
                "VALUES('测试HTTPS','BJ','province',"
                "'http://www.gov.cn/test/https1.html','th','',"
                "'extract_failed_retryable',datetime('now'),datetime('now'),datetime('now'))"
            ).lastrowid
            bid = p.conn.execute(
                "INSERT INTO crawl_batches(started_at,trigger) "
                "VALUES(datetime('now'),'t')").lastrowid
            p.conn.execute(
                "INSERT INTO discovered_items(source_id, url, title, discovered_at, "
                "policy_id, batch_id) VALUES(?,?,?,?,?,?)",
                (sid, "http://www.gov.cn/test/https1.html", "t",
                 "2026-01-01 00:00:00", pid, bid))
            p.conn.execute(
                "INSERT INTO policy_sources(policy_id, source_id, discovered_url, "
                "discovered_at, is_canonical) VALUES(?,?,?,?,1)",
                (pid, sid, "http://www.gov.cn/test/https1.html", "2026-01-01 00:00:00"))
            p.conn.commit()
            bad = ExtractedDoc(url="http://www.gov.cn/test/https1.html", text="现将")
            good = ExtractedDoc(url="https://www.gov.cn/test/https1.html",
                                text="国务院关于加强监管的指导意见全文" * 50)
            good.extracted_ok = True
            good.quality_score = 0.85
            good.files = [FileRecord(role="main",
                                     url="https://www.gov.cn/test/https1.html",
                                     text=good.text, extracted_ok=True,
                                     real_type="html", quality_score=0.85)]
            calls = []

            def fake_api(src_row, item, policy_row=None):
                u = item.url
                calls.append(u[:60])
                return good if u.startswith("https://") else bad

            with mock.patch.object(p, "_extract_with_api", side_effect=fake_api):
                p._fetch_and_store(pid)
            self.assertEqual(len(calls), 2, "应先HTTP后HTTPS两次尝试")
            self.assertTrue(calls[0].startswith("http://"))
            self.assertTrue(calls[1].startswith("https://"))
            r = p.conn.execute(
                "SELECT processing_status, length(full_text) tl "
                "FROM policies WHERE policy_id=?", (pid,)).fetchone()
            self.assertEqual(r["processing_status"], "fetched", "HTTPS应救回")
            self.assertGreater(r["tl"] or 0, 100)

    def test_https_failure_keeps_http_evidence(self):
        """HTTPS失败不丢弃HTTP证据（保留failed状态可重试）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            p = Pipeline(db_path=os.path.join(td, "t2.db"))
            sid = p.conn.execute("SELECT source_id FROM sources LIMIT 1").fetchone()[0]
            pid = p.conn.execute(
                "INSERT INTO policies(title, region_id, administrative_level, canonical_url, "
                "title_norm, full_text, processing_status, first_seen_at, created_at, updated_at) "
                "VALUES('测试HTTPS2','BJ','province',"
                "'http://www.gov.cn/test/https2.html','th2','',"
                "'extract_failed_retryable',datetime('now'),datetime('now'),datetime('now'))"
            ).lastrowid
            bid = p.conn.execute(
                "INSERT INTO crawl_batches(started_at,trigger) "
                "VALUES(datetime('now'),'t')").lastrowid
            p.conn.execute(
                "INSERT INTO discovered_items(source_id, url, title, discovered_at, "
                "policy_id, batch_id) VALUES(?,?,?,?,?,?)",
                (sid, "http://www.gov.cn/test/https2.html", "t2",
                 "2026-01-01 00:00:00", pid, bid))
            p.conn.execute(
                "INSERT INTO policy_sources(policy_id, source_id, discovered_url, "
                "discovered_at, is_canonical) VALUES(?,?,?,?,1)",
                (pid, sid, "http://www.gov.cn/test/https2.html", "2026-01-01 00:00:00"))
            p.conn.commit()
            bad = ExtractedDoc(url="http://www.gov.cn/test/https2.html", text="现将")
            worse = ExtractedDoc(url="https://www.gov.cn/test/https2.html", text="x")

            def fake_api(src_row, item, policy_row=None):
                return worse if item.url.startswith("https://") else bad

            with mock.patch.object(p, "_extract_with_api", side_effect=fake_api):
                p._fetch_and_store(pid)
            r = p.conn.execute(
                "SELECT processing_status, canonical_url FROM policies "
                "WHERE policy_id=?", (pid,)).fetchone()
            self.assertIn(r["processing_status"],
                          ("extract_failed_retryable", "review_pending", "dead_letter"))
            self.assertTrue(r["canonical_url"].startswith("http://"),
                            "原始HTTP证据保留")


if __name__ == "__main__":
    unittest.main(verbosity=2)
